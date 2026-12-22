import logging
from concurrent.futures import ProcessPoolExecutor, as_completed

import django
from django.core.management.base import BaseCommand
from django.db import connections
from django.db.models import Exists, OuterRef, Q
from custom_code import event_functions

logger = logging.getLogger(__name__)


# The number of events linked to each event (by the Event's pk), for the fits to record as they go
LINKED_EVENTS = {}


def _init_worker(linked_events=None):
    """
    Runs once in each worker process before it handles any tasks.

    A worker process started via ``multiprocessing``'s ``spawn`` method (the
    default on macOS/Windows) is a fresh interpreter with no initialized
    Django app registry, so importing Django models before this runs would
    raise AppRegistryNotReady. Also drops any DB connection the process might
    have inherited from the parent (relevant under ``fork``, the Linux
    default) -- connections must never be shared across processes, so each
    worker opens its own the next time it touches the DB.
    """
    django.setup()
    connections.close_all()
    LINKED_EVENTS.update(linked_events or {})


def fit_event(event_pk):
    """
    Run a full suite of models for a single event's photometry and store the
    results. Runs in a worker process.

    Imports of Django models are deferred to inside this function (and
    _init_worker above), rather than at module level, so that unpickling this
    function in a freshly spawned worker doesn't trigger those imports before
    _init_worker's django.setup() call has run.

    :param event_pk: primary key of the Target to fit.
    :returns: (event_pk, target_name_or_None, success, error_message_or_None)
    """
    from custom_code.models import Event

    try:
        qs = Event.objects.filter(pk=event_pk)
    except Event.DoesNotExist:
        return event_pk, None, False, 'Unknown event'

    if qs.count() > 0:
        for e in qs:
            try:
                event_functions.run_event_modeling(e, LINKED_EVENTS.get(e.pk))

                return event_pk, e.event_id, True, None

            except Exception as e:
                logger.exception('Fit failed for event ' + e.event_id + ', ' + e.target.name)
                return event_pk, e.event_id, False, str(e)

    return event_pk, None, False, 'No events found for this target'


class Command(BaseCommand):
    help = 'Fit all FFP candidates with microlensing models, in parallel'

    def add_arguments(self, parser):
        parser.add_argument(
            '--all-events', action='store_true',
            help='Model all events'
        )
        parser.add_argument(
            '--max-workers', type=int, default=5,
            help='Number of fitting processes to run in parallel (default: 5)'
        )

    def handle(self, *args, **options):
        from custom_code.models import Event, ModelingProcess
        from custom_code import diagnostics
        from django.utils import timezone
        from datetime import timedelta

        max_workers = options['max_workers']

        # First perform a cluster analysis on all known Events in order to identify
        # clusters in RA, Dec and time
        events_list = Event.objects.all()
        linked_events = diagnostics.link_events(events_list, plot=False)

        # Events that have been modeled successfully are modeled again 2 days and 7 days after they
        # were created (each window is a day wide, so this is meant to be run once a day).  Events
        # that haven't are attempted on every run, but only until 7 days after they were created.
        current_time = timezone.now()
        if options['all_events']:
            qs = Event.objects.all()
        else:
            modeled = Exists(ModelingProcess.objects.filter(
                event=OuterRef('pk'), status=ModelingProcess.ProcessStatus.complete
            ))
            rerun_due = (
                Q(created_at__range=(
                    current_time - timedelta(days=2.5), current_time - timedelta(days=1.5))
                ) | Q(
                    created_at__range=(current_time - timedelta(days=7.5),
                                       current_time - timedelta(days=6.5))
                )
            )
            qs = Event.objects.filter(
                Q(modeled, rerun_due)
                | Q(~modeled, created_at__gte=current_time - timedelta(days=7))
            )

        event_pks = list(qs.values_list('pk', flat=True))

        logger.info('Fitting ' + str(len(event_pks)) + ' events with up to ' + str(max_workers) + ' parallel workers')

        if not event_pks:
            logger.info('No events need fitting')
            return

        # Release this process's DB connection before spawning workers;
        # connections must never be shared across processes.
        connections.close_all()

        succeeded = []
        failed = []

        with ProcessPoolExecutor(
            max_workers=max_workers, initializer=_init_worker, initargs=(linked_events,)
        ) as executor:
            futures = {executor.submit(fit_event, pk): pk for pk in event_pks}

            for future in as_completed(futures):
                pk = futures[future]
                try:
                    _, name, success, error = future.result()
                except Exception as err:
                    logger.exception('Worker process crashed while fitting event pk= ' + str(pk))
                    failed.append((pk, str(err)))
                    continue

                if success:
                    succeeded.append(name)
                    logger.info('Completed fit for ' + name)
                else:
                    failed.append((name or pk, error))
                    logger.error(f'Failed fit for {name or pk}: {error}')

        logger.info('Finished: ' + str(len(succeeded)) + ' succeeded, ' + str(len(failed)) + ' failed')
        for name, error in failed:
            logger.error(f'  {name}: {error}')
