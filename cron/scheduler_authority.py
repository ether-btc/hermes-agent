"""Transport-only cron execution; output/delivery remain with the firing scheduler."""
import asyncio
import hashlib
import json
import uuid
from typing import Any


class CronExecutionUnknown(RuntimeError):
    """The owner may have accepted this fire; never book it as failed or re-fire."""


def is_update_fence(exc: BaseException) -> bool:
    """True for the exact ``_fenced_verdict`` refusal while an update owns the install.

    ``ensure_gateway_runtime`` refuses to start or replace the gateway under this fence, so a
    fresh fire was never admitted and no agent ran. Other ``GatewayUnavailableError`` verdicts
    (``starting``, ``inaccessible``, ...) are not the update fence and keep their current path."""
    from hermes_cli.gateway_client import GatewayUnavailableError

    return (isinstance(exc, GatewayUnavailableError)
            and exc.state == 'draining' and exc.reason_code == 'update_paused')


def _update_fence_since(job):
    """This occurrence's first hold start; reset when occurrence or last_fire_error changes."""
    from cron import jobs as J

    stamp = job.get('last_fire_error') or {}
    return J._parse_aware(stamp.get('update_fence_since')) if isinstance(stamp, dict) else None


def _update_fence_due(job):
    """Occurrence identity is UTC, but next_run_at must carry the schedule's local offset.

    In particular an unpinned Chicago job written as UTC trips the due scan's timezone-migration
    repair, which interprets UTC wall digits as a future local time and skips the occurrence.
    Use the same zone helper/normalizer as the due scan, not scheduled_instant's wire format.
    """
    from cron import jobs as J, jobs_time

    due = J._parse_aware(job.get('_scheduled_instant'), jobs_time.zone_for_job(job))
    return due.isoformat() if due is not None else None


def _update_fence_active():
    """Read the same install/profile markers as ensure_gateway_runtime; never spawn a gateway."""
    from hermes_cli.gateway_runtime import _update_fenced
    from hermes_constants import get_default_hermes_root, get_hermes_home, get_process_hermes_home

    return _update_fenced({get_hermes_home(), get_process_hermes_home(), get_default_hermes_root()})


def defer_update_fenced_jobs(due_jobs):
    """Cool down known update refusals BEFORE advance, execution creation or worker launch.

    Reuse the unreachable ladder's first delay (5m), not a new knob. At the dispatch hold's
    existing maximum (30m) this gate opens and the next fence refusal fails normally, with
    an incident and notice. Read-only fence discovery lets a recovered install retry immediately.
    """
    from cron import jobs as J
    from cron.dispatch_hold import MAX_EXTENSION_SECONDS, note_held
    from cron.unreachable_retry import RETRY_DELAYS_SECONDS

    now = J._hermes_now()
    admitted = []
    active = None  # at most one read-only marker check per tick, and only for known holds
    for job in due_jobs:
        stamp = job.get('last_fire_error') or {}
        since = _update_fence_since(job)
        at = J._parse_aware(stamp.get('at')) if isinstance(stamp, dict) else None
        if (job.get('no_agent') or since is None or at is None
                or not 0 <= J._elapsed_seconds(now, since) < MAX_EXTENSION_SECONDS
                or not 0 <= J._elapsed_seconds(now, at) < RETRY_DELAYS_SECONDS[0]):
            admitted.append(job)
            continue
        if active is None:
            active = _update_fence_active()
        if not active:
            admitted.append(job)
            continue

        def apply(jobs, _i, stored):
            # Never clear a concurrent fire's claims or overwrite an edit/new run-now.
            if (stored.get('fire_claim') is not None
                    or stored.get('last_fire_error') != stamp
                    or any(stored.get(key) != job.get(key) for key in (
                        'schedule', 'timezone', 'enabled', 'state', 'manual_run_at',
                        'manual_run_prompt', 'last_dispatch', 'run_claim'))):
                return False
            stored.pop('pending_slot', None)
            if stored.get('run_claim') is not None:
                stored['run_claim'] = None
            due = _update_fence_due(job)
            if due is not None:
                stored['next_run_at'] = due
            J.save_jobs(jobs)
            return True

        if J._under_fire_fence(job['id'], lambda: J._with_job(job['id'], apply, False)):
            note_held()
        else:
            admitted.append(job)  # race/changed job: let the ordinary claim decide
    return admitted


def hold_update_fenced_fire(job, execution_id, fire_owner=None, *, dispatch_claimed=False) -> bool:
    """Hold definite non-admission for at most dispatch_hold's existing 30 minute window.

    Restore the occurrence and refund a one-shot's dispatch under its owner fence. Manual fires
    are dropped (not retried): consume only their own prompt markers, preserving a new run-now
    queued during the fire via extra_fire's bookkeeping. Return False at the bound so the caller
    books the ORIGINAL refusal as a normal failure, including incident and notice.
    """
    from cron import executions as E, extra_fire
    from cron import jobs as J
    from cron.dispatch_hold import MAX_EXTENSION_SECONDS, note_held

    job_id = str(job['id'])
    due = _update_fence_due(job)
    restore_due = due is not None and job.get('schedule', {}).get('kind') in {'cron', 'interval'}
    undo_dispatch = bool(dispatch_claimed and job.get('schedule', {}).get('kind') == 'once'
                         and not extra_fire.is_extra(job))

    def apply(jobs, _i, stored):
        if fire_owner is not None:
            claim = stored.get('fire_claim')
            if not isinstance(claim, dict) or claim.get('by') != fire_owner:
                return False  # claim moved; never touch the replacement owner's state
        elif stored.get('fire_claim') is not None:
            return False  # an unclaimed/direct caller cannot release somebody else's claim
        occ = due
        prev = stored.get('last_fire_error') or {}
        prev_since = J._parse_aware(prev.get('update_fence_since')) if isinstance(prev, dict) else None
        now = J._hermes_now()
        since = (prev_since if isinstance(prev, dict) and prev.get('update_fence_due') == occ
                 and prev_since is not None else now)
        if J._elapsed_seconds(now, since) < 0:
            since = now  # clock rollback/corrupt future stamps must not create an hours-long hold
        if J._elapsed_seconds(now, since) >= MAX_EXTENSION_SECONDS:
            return False  # stop suppressing failures: the caller records and notifies normally
        stored['last_fire_error'] = {
            'at': now.isoformat(), 'update_fence_since': since.isoformat(), 'update_fence_due': occ,
            'detail': 'Held: gateway fenced for update; retry in 5 minutes; hold limited to 30 minutes.'}
        # A run-now queued AFTER this claim is its own fire. Do not consume its markers/slot.
        queued = extra_fire.queued(stored)
        if not queued:
            for key in ('manual_run_at', extra_fire.RESTORE_KEY, 'manual_run_prompt'):
                stored.pop(key, None)
        stored['fire_claim'] = None
        stored.pop('pending_slot', None)
        if stored.get('run_claim') is not None:
            stored['run_claim'] = None
        if restore_due and not queued:
            stored['next_run_at'] = due
        if undo_dispatch:
            repeat = stored.get('repeat')
            if isinstance(repeat, dict) and isinstance(repeat.get('completed'), int) and repeat['completed'] > 0:
                repeat['completed'] -= 1
        J.save_jobs(jobs)
        return True

    if not J._under_fire_fence(job_id, lambda: J._with_job(job_id, apply, False)):
        return False
    note_held()
    E.finish_execution(execution_id, success=False, cancelled=True,
                       error='held: gateway fenced for update')
    return True


def job_executes_in_gateway(job: dict) -> bool:
    """Whether *job*'s work runs inside the gateway process via ``run_canonical_job``.

    Only script-only jobs (``no_agent=True``) execute inside an external worker process; every
    other job submits its turn back to the gateway over RPC, so a gateway restart ends the fire
    even when the observing worker owns its own transient systemd scope.
    """
    return not bool(job.get("no_agent"))


def external_worker_is_restart_safe(job: dict, dispatch_mode: str) -> bool:
    """True only when the worker owns its own scope AND executes *job* outside the gateway."""
    return dispatch_mode == "scoped" and not job_executes_in_gateway(job)


def external_worker_work_label(job: dict) -> str:
    """Log description of where an external worker's job actually executes."""
    return "gateway (a restart ends this fire)" if job_executes_in_gateway(job) else "worker"


def journal_path(job_id, request_id):
    from hermes_constants import get_hermes_home
    key = hashlib.sha256(json.dumps([job_id, request_id]).encode()).hexdigest()
    return get_hermes_home() / 'cron' / 'admissions' / (key + '.json')


def _pause_identity(paused):
    """The exact pause this recovery uncertainty caused, so only that pause is ever lifted."""
    return {'paused_at': paused.get('paused_at'), 'reason': paused.get('paused_reason')} if paused else True


def replayable_completions(job_id, completions):
    """The recorded completion ids whose admission journal still exists: only journal recovery
    can replay a completion into ``mark_job_run``, so an id without one is a dead tombstone."""
    return [eid for eid in completions or () if journal_path(job_id, eid).exists()]


def pause_for_unknown(job_id, execution_id, reason):
    """The firer pauses the job for this fire's unverified admission and records that exact pause
    on the fire's journal, so the receipt that later proves the run terminal can lift it."""
    from cron.jobs import pause_job
    from utils import atomic_json_write
    paused = pause_job(job_id, reason=reason)
    journal = journal_path(job_id, execution_id)
    if paused and journal.exists():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        record['pause_recorded'] = _pause_identity(paused)
        atomic_json_write(journal, record, mode=0o600, fsync_dir=True)


def _lift_pause(job_id, pause):
    """A verified terminal receipt resolved the uncertainty that paused the schedule: resume it iff
    the job is still held by exactly that pause (an operator's own pause/resume is never touched)."""
    from cron.jobs import get_job, resume_job
    job = get_job(job_id) if isinstance(pause, dict) else None
    if (job is not None and job.get('state') == 'paused'
            and (job.get('paused_at'), job.get('paused_reason')) == (pause['paused_at'], pause['reason'])):
        try:
            resume_job(job_id)
        except ValueError:  # a one-shot whose instant has passed stays paused for the operator
            pass


def run_canonical_job(job, *, extra_prompt=None, cancel_event=None, execution_id=None, pregate=None, booked=None):
    """Admit and observe one agent fire.

    ``pregate()`` -> ``(early_result, prepared)``: the firer's gates (cron/scheduler_pregate.py), run
    only for a fresh identity and only once the owner receiving this submission affirms it consumes
    forwarded output (in-process owner, or ``consumes_prepared`` on this connection's ``recover``).
    An early result returns with nothing admitted; ``prepared`` rides the journal record, outside
    params. ``booked``: the result a finished ledger identity already booked; such an identity is
    only observed (its existing admission) and never submitted again."""
    from gateway.session_cron import owner_for_home, operation
    from hermes_cli.gateway_client import connect_gateway
    from hermes_constants import get_hermes_home
    from storage_user_copy import error_type_name
    from utils import atomic_json_write

    request_id = execution_id or job.get('execution_id')
    if not request_id:
        request_id = job['execution_id'] = uuid.uuid4().hex
    params = {'job_id': job['id'], 'request_id': request_id,
              'extra_prompt': extra_prompt}
    root = get_hermes_home() / 'cron' / 'admissions'
    journal = journal_path(params['job_id'], params['request_id'])
    record: dict[str, Any] = {'params': params, 'receipt': None}
    if journal.exists():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        if record['params'] != params:
            raise CronExecutionUnknown('cron admission identity conflict')
    attempted = journal.exists()
    owner = owner_for_home(get_hermes_home())

    def write_journal():
        root.mkdir(parents=True, exist_ok=True)
        atomic_json_write(journal, record, mode=0o600, fsync_dir=True)

    async def save():
        # ``observe`` runs on the owner loop when this process owns the profile: the fsynced journal
        # write (file and directory) waits in a worker, and still completes before the next step.
        await asyncio.to_thread(write_journal)

    def gate(prepared_now):
        early, prepared = prepared_now
        if early is None:
            record['prepared'] = prepared
        return early

    async def observe(call):
        nonlocal attempted
        if booked is not None:
            state = await call('recover', params)
            if state['status'] == 'missing':
                return tuple(record.get('refusal') or booked)
            return await poll(call, {'session_id': state['session_id'], 'admission_id': state['admission_id']})
        attempted = True
        await save()
        try:
            receipt = await call('submit', params)
        except Exception as exc:
            from hermes_cli.gateway_client import GatewayRPCError
            # A returned owner exception is definite; a transport disconnect is not. Even an
            # owner error after commit must retain the admitted identity, so verify its absence.
            if owner is not None or isinstance(exc, GatewayRPCError):
                state = await call('recover', params)
                if state['status'] == 'missing':
                    error = f'{error_type_name(exc)}: {exc}'
                    result = [False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error]
                    record['refusal'] = result
                    record['job'] = dict(job)
                    await save()
                    return tuple(result)
                if state['status'] not in {'queued', 'started', 'terminal'}:
                    raise
                # Admitted before the answer was lost: observe it through the recovered receipt.
                receipt = {'session_id': state['session_id'], 'admission_id': state['admission_id']}
            else:
                raise
        record['receipt'] = receipt
        await save()
        return await poll(call, receipt)

    async def poll(call, receipt):
        delay, progress = .1, None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                await call('cancel', receipt)
            state = await call('status', receipt)
            if state.get('progress_at') not in (None, progress):
                # The owner's agent is still working: refresh OUR ledger row (the owner's stamp is
                # fenced to the row's owner), once per owner stamp, so the stale-claim sweep measures
                # the run's silence. A wedged owner stops stamping and the sweep still fires.
                from cron.executions import touch_execution_progress
                progress = state['progress_at']
                await asyncio.to_thread(touch_execution_progress, request_id)
            if state['status'] == 'terminal':
                job.update(state.get('job_flags') or {})
                # The run's own session holds its answer; delivery names it (see _deliver_result).
                job['_run_session_id'] = receipt.get('session_id')
                return tuple(state['result'])
            if state['status'] == 'unknown':
                raise CronExecutionUnknown('unknown_execution: cron admission was not replayed')
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)

    async def remote():
        async with connect_gateway() as client:
            async def call(op, data):
                return await client.rpc('cron.' + op, **data)
            if pregate is not None and not attempted and booked is None:
                # Negotiated on the connection that will receive the submission: an owner that does
                # not affirm it reads forwarded output would run the gates again, so it gets none.
                # A fresh nonce in a marker beside this journal; an owner that echoes it reads this journal.
                marker, nonce = journal.with_suffix('.pregate'), uuid.uuid4().hex
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(nonce, encoding='utf-8')
                try:
                    probe = await call('recover', params)
                finally:
                    marker.unlink(missing_ok=True)
                if probe.get('status') == 'missing' and probe.get('consumes_prepared') == nonce:
                    early = gate(await asyncio.to_thread(pregate))
                    if early is not None:
                        return tuple(early)
            return await observe(call)

    try:
        if owner is not None:
            authority, loop = owner
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                raise RuntimeError('cron synchronous execution must run off the owner event loop')
            if pregate is not None and not attempted and booked is None:
                early = gate(pregate())  # this process's own owner reads forwarded output
                if early is not None:
                    return tuple(early)
            return asyncio.run_coroutine_threadsafe(
                observe(lambda op, data: operation(authority, op, data)), loop).result()
        return asyncio.run(remote())
    except Exception as exc:
        if attempted:
            raise CronExecutionUnknown(f'Cron execution unverified; reconcile {journal}: {exc}') from exc
        if is_update_fence(exc):
            # Held, not failed: the firer restores the due instant without incident or notice.
            raise
        error = f'{error_type_name(exc)}: {exc}'
        return False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error

def _retire_deleted_job(state, params, journal):
    """Retire the admission of a job deleted before its receipt was recovered, publishing nothing.

    The live tail refuses a deleted job's output and delivery through its fire-claim fence, and
    lets them through only for a run that removed its own record (``self_removal_delivery_allowed``,
    a marker local to that run). Recovery fences on no claim and is never that run, so a missing
    record means the operator deleted the job: saving would re-create the output directory
    ``remove_job`` deleted and delivering would announce a job that no longer exists."""
    from cron.executions import recover_receipted_execution
    from cron.jobs import get_job
    if state['status'] not in {'missing', 'terminal'} or get_job(params['job_id']) is not None:
        return False
    if state['status'] == 'terminal':
        recover_receipted_execution(params['request_id'], params['job_id'], success=False,
                                    error='Cron job removed before its result was recovered')
    journal.unlink(missing_ok=True)
    return True


def reconcile_pending(*, allow_connect=True):
    """Observe prepared fires; never submit missing or interrupted work.

    With allow_connect=False, a headless tick leaves durable receipts for the next
    live owner instead of ensuring or spawning a gateway.
    """
    from gateway.session_cron import owner_for_home, operation
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_client import connect_gateway
    from cron.executions import FIRER_FINISHED_STATES, execution_owner_live, get_execution
    from cron.jobs import get_job, pause_job
    from cron.scheduler import (_RunDelivery, _FireOwnership, _apply_agent_failure_marker,
                                _fire_secret_scope, _save_compose_deliver)
    from cron.scheduler_bookkeeping import fail_empty_response, finish_completed_run
    from utils import atomic_json_write
    import logging

    root = get_hermes_home() / 'cron' / 'admissions'
    for journal in sorted(root.glob('*.json')):
        try:
            record = json.loads(journal.read_text(encoding='utf-8-sig'))
            params = record['params']
            if journal != journal_path(params['job_id'], params['request_id']):
                raise ValueError('cron journal identity conflict')
            if execution_owner_live(params['request_id'], params['job_id']):
                # Its firer (this process included) still owns the row and its tail: re-saving the
                # output or re-marking the job on every tick would duplicate its side effects.
                continue
            row = get_execution(params['request_id'])
            if row is not None and row['job_id'] == params['job_id'] and row['status'] in FIRER_FINISHED_STATES:
                # The firer booked this attempt's terminal outcome itself (ownership lost, shutdown
                # interrupt, a crashed tail): the receipt is not a result to save or deliver again.
                journal.unlink(missing_ok=True)
                continue
            if 'refusal' in record:
                state = {'status': 'terminal', 'result': record['refusal'], 'job': record['job']}
            else:
                owner = owner_for_home(get_hermes_home())
                if owner is None and not allow_connect:
                    continue
                async def observe():
                    if owner is not None:
                        return await operation(owner[0], 'recover', params)
                    async with connect_gateway() as client:
                        return await client.rpc('cron.recover', **params)
                if owner is not None:
                    state = asyncio.run_coroutine_threadsafe(observe(), owner[1]).result(timeout=20)
                else:
                    state = asyncio.run(observe())
            if _retire_deleted_job(state, params, journal):
                continue
            if state['status'] == 'missing':
                # The owner holds no admission for this fire: a definite non-admission, booked as
                # the same failed run the in-submit refusal books. Only ``unknown`` pauses.
                current = get_job(params['job_id'])
                error = 'Cron admission missing: the owner never admitted this fire'
                state = {'status': 'terminal', 'job': current,
                         'result': [False, f'# Cron Job: {params["job_id"]} (FAILED)\n\n{error}\n', '', error]}
            if state['status'] != 'terminal':
                if state['status'] == 'unknown' and not record.get('pause_recorded'):
                    reason = 'Canonical cron unknown; no automatic re-execution'
                    record['pause_recorded'] = _pause_identity(pause_job(params['job_id'], reason=reason))
                    atomic_json_write(journal, record, mode=0o600, fsync_dir=True)
                continue
            success, output, answer, error = state['result']
            job = dict(state['job'], **(state.get('job_flags') or {}))
            job['execution_id'] = params['request_id']
            job['_run_session_id'] = state.get('session_id')
            # The same result verdicts as the ordinary tail: an agent-declared [CRON_FAILURE] and a
            # blank answer are failures, whichever process books them.
            success, error, declared = _apply_agent_failure_marker(job, success, error, answer)
            delivery = _RunDelivery(job, success, error, agent_declared=declared)
            # The canonical receipt supplies the result; a dead scheduler's fire claim does not
            # authorize replay and must not prevent finishing its durable bookkeeping.
            fence = _FireOwnership(dict(job, fire_claim=None))
            # The fire body resolves delivery inside the firing profile's secret scope
            # (_install_fire_secret_scope); recovery runs on the tick path, which installs none, so
            # the recovery tail must bind the same scope itself: the delivery lookup reads
            # <PLATFORM>_HOME_CHANNEL through get_secret and fails closed under multiplexing (#151918).
            with _fire_secret_scope():
                _save_compose_deliver(delivery, fence, answer, output, adapters=None, loop=None,
                                     verbose=False, execution_token=None)
                fail_empty_response(delivery, answer)
            if finish_completed_run(delivery, None, params['request_id'], recovered=True):
                _lift_pause(params['job_id'], record.get('pause_recorded'))
        except Exception:
            logging.getLogger(__name__).warning('Cron receipt recovery deferred: %s', journal, exc_info=True)
