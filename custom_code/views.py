import math
import posixpath

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.http import FileResponse, Http404, JsonResponse
from django.utils import timezone
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic.base import TemplateView, View
from django.views.generic.edit import CreateView
from django.views.generic.detail import DetailView
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.conf import settings
from django import forms
from guardian.shortcuts import get_objects_for_user
from tom_common.htmx_table import HTMXTableViewMixin
from tom_targets.models import Target
from tom_dataproducts.models import PhotometryReducedDatum
from tom_dataproducts.forms import DataShareForm
from django_filters.views import FilterView

from .models import (RGESAlert, Event, EventModel, AlertIngest, ModelingProcess, MODEL_TYPE_CLASSES,
                     PSPLModel, FSPLModel, WideBoundPlanetModel,
                     DavenportFlareModel, PitkinFlareModel)
from .filters import (
    RGESAlertFilterSet, EventModelFilterSet, CutfileFilterSet, EventFilterSet,
    CUTFILE_SOURCE_PARAMS, DIAGNOSTIC_FIELDS, latest_diagnostics_by_target,
    annotate_event_diagnostics, latest_event_diagnostics, latest_event_diagnostics_by_event, current_models,
    annotate_best_model, models_by_chisq
)
from .tables import (RGESAlertTable, EventModelTable, EventTable, TargetEventTable, CutfileTable,
                     EVENT_TABLE_DIAGNOSTICS)
from .forms import (RGESAlertForm, PSPLModelForm, FSPLModelForm, WideBoundPlanetModelForm,
                    DavenportFlareModelForm, PitkinFlareModelForm)

class RGESAlertListView(LoginRequiredMixin, HTMXTableViewMixin, FilterView):
    """
    View for listing RGES alerts in the TOM. Requires the user to be logged in;
    anonymous users are redirected to login.
    """
    template_name = 'custom_code/rgesalerts_list.html'
    paginate_by = 20
    strict = False
    model = RGESAlert
    filterset_class = RGESAlertFilterSet
    table_class = RGESAlertTable

    ordering = ['-created_at']

    def get_context_data(self, *args, **kwargs):
        """
        Adds the number of alerts visible and the query string to the context object.

        :returns: context dictionary
        :rtype: dict
        """
        context = super().get_context_data(*args, **kwargs)
        context['alert_count'] = context['record_count']
        context['query_string'] = self.request.META['QUERY_STRING']

        return context


class RGESAlertCreateView(LoginRequiredMixin, CreateView):
    """
    View for creating an RGESAlert. Requires the user to be logged in.
    """
    template_name = 'custom_code/rgesalert_form.html'
    model = RGESAlert
    form_class = RGESAlertForm

    def get_success_url(self):
        return reverse('candidates:list')

def running_ingests_context():
    """
    For a page to say if alerts are being ingested now, as what it shows may be incomplete, and change
    as the ingest goes on: how many ingests are running (ingests_running) and when the first began
    (ingest_started_at).
    """
    ingest = AlertIngest.running().aggregate(count=models.Count('pk'), since=models.Min('started_at'))
    return {'ingests_running': ingest['count'], 'ingest_started_at': ingest['since']}


class EventListView(LoginRequiredMixin, HTMXTableViewMixin, FilterView):
    """
    View to list all Events, across every target. Requires the user to be
    logged in; anonymous users are redirected to login. See
    TargetEventListView for the version scoped to one target's Events tab.
    """
    template_name = 'custom_code/events_list.html'
    paginate_by = 20
    strict = False
    model = Event
    filterset_class = EventFilterSet
    table_class = EventTable

    # Event has no created_at/timestamp field (unlike EventModel/RGESAlert),
    # so -start_time (most recent event window first) is the closest
    # available equivalent to this app's usual "newest first" default.
    ordering = ['-start_time']

    # The diagnostics the table shows, which an event has a set of for each time it was modeled: the
    # latest set is added to each event, as attributes, for the table to show and sort on
    diagnostic_columns = EVENT_TABLE_DIAGNOSTICS

    def get_queryset(self, *args, **kwargs):
        queryset = super().get_queryset(*args, **kwargs)
        return annotate_event_diagnostics(queryset, self.diagnostic_columns)

    def get_context_data(self, *args, **kwargs):
        """
        Adds the number of models visible and the query string to the context object.

        :returns: context dictionary
        :rtype: dict
        """
        context = super().get_context_data(*args, **kwargs)
        context['event_count'] = context['record_count']
        context['query_string'] = self.request.META['QUERY_STRING']

        return context

class EventDetailView(LoginRequiredMixin,DetailView):
    """
    View that handles the display of the target details.
    """
    template_name = 'custom_code/event_detail.html'
    model = Event

    def get_queryset(self, *args, **kwargs):
        qs = super().get_queryset(*args, **kwargs)
        if not qs.exists() and Event.objects.filter(pk=self.kwargs.get("pk")).exists():
            raise PermissionDenied('You do not have permission to view this event')
        else:
            return qs

    def get_context_data(self, *args, **kwargs):
        """
        :returns: context object
        :rtype: dict
        """
        context = super().get_context_data(*args, **kwargs)
        context['event'] = self.object
        context['target'] = self.object.target

        # The diagnostics of the latest completed modeling of the event (none, if it hasn't been)
        diagnostics = latest_event_diagnostics().filter(process__event=self.object).select_related('process').first()
        context['diagnostics'] = diagnostics
        context['source_diagnostics'] = latest_diagnostics_by_target(
                                        [self.object.target_id]).get(self.object.target_id)
        context['modeling_process'] = diagnostics.process if diagnostics else None
        context.update(running_ingests_context())

        # When the event began being modeled, if that is going on now: until it ends, what is shown
        # is still of the modeling before
        modeling = ModelingProcess.running().filter(event=self.object).order_by('started_at').first()
        context['event_modeling_started_at'] = modeling.started_at if modeling else None
        return context


class EventAlertsView(LoginRequiredMixin, TemplateView):
    """
    Renders the RGESAlerts associated with one Event (?event=<pk>) into the
    same panel used for EventModel fit parameters. A single Event can have
    multiple alerts, since different detection pipelines (Aethra, neural
    network, MSOS) can each raise their own alert for it.
    """
    template_name = 'custom_code/partials/event_alerts.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event = get_object_or_404(Event, pk=self.request.GET.get('event'))
        context['event'] = event
        context['alerts'] = event.alerts.all()
        return context


class TargetEventListView(EventListView):
    """
    Events tab on TargetDetailView -- scopes EventListView to one target's
    Events (?target=<pk>, baked into the tab's hx-get URL by target_events_tab.html)
    and swaps in TargetEventTable, which drops the now-redundant target column.
    """
    table_class = TargetEventTable
    diagnostic_columns = []

    def get_queryset(self, *args, **kwargs):
        queryset = super().get_queryset(*args, **kwargs)
        target_id = self.request.GET.get('target')
        if target_id:
            queryset = queryset.filter(target_id=target_id)
        return queryset


class EventModelListView(LoginRequiredMixin, HTMXTableViewMixin, FilterView):
    """
    View for listing EventModels (of any type) in the TOM. Requires the user
    to be logged in; anonymous users are redirected to login.
    """
    template_name = 'custom_code/eventmodels_list.html'
    paginate_by = 20
    strict = False
    model = EventModel
    filterset_class = EventModelFilterSet
    table_class = EventModelTable

    ordering = ['-created_at']

    def get_queryset(self, *args, **kwargs):
        # Optional scoping to one Event's models -- used by the Events tab on
        # TargetDetailView (see EventTable.render_event_id), which links each
        # event_id to ?event=<pk> here. The standalone EventModel list page
        # doesn't set this param, so it shows the models of every event.
        # Of each event, those of its latest completed modeling: not the sets it has had before
        queryset = current_models(super().get_queryset(*args, **kwargs))
        event_id = self.request.GET.get('event')
        if event_id:
            queryset = queryset.filter(event_id=event_id)
        return queryset

    def get_context_data(self, *args, **kwargs):
        """
        Adds the number of models visible and the query string to the context object.

        :returns: context dictionary
        :rtype: dict
        """
        context = super().get_context_data(*args, **kwargs)
        context['model_count'] = context['record_count']
        context['query_string'] = self.request.META['QUERY_STRING']

        return context


class EventModelParametersView(LoginRequiredMixin, TemplateView):
    """
    Renders the type-specific fit parameters for one EventModel row (?model=<pk>).
    Requires the user to be logged in.
    """
    template_name = 'custom_code/partials/event_model_parameters.html'

    PARAMETER_DECIMAL_PLACES = {
        't0': 5, 't0_error': 5,
        'u0': 4, 'u0_error': 4,
        'tE': 3, 'tE_error': 3,
        'piEN': 4, 'piEN_error': 4,
        'piEE': 4, 'piEE_error': 4,
        'rho': 5, 'rho_error': 5,
        'chisq': 3, 'BIC': 3,
        'tau': 2, 'tau_threshold': 2,
    }
    DEFAULT_PARAMETER_DECIMAL_PLACES = 3

    def _format_value(self, field_name, value):
        if isinstance(value, float):
            places = self.PARAMETER_DECIMAL_PLACES.get(field_name, self.DEFAULT_PARAMETER_DECIMAL_PLACES)
            return f'{value:.{places}f}'
        return value

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base = get_object_or_404(EventModel, pk=self.request.GET.get('model'))
        model_class = MODEL_TYPE_CLASSES.get(base.model_type)

        parameters = []
        blend_parameters = None
        if model_class:
            instance = get_object_or_404(model_class, pk=base.pk)

            # (field_name, verbose_name, raw_value), in declaration order.
            # Exclude the parallax parameters since we don't fit for these.
            fields = []
            for field in type(instance)._meta.local_fields:
                if getattr(field.remote_field, 'parent_link', False):
                    continue
                if field.verbose_name in ['piEE', 'piEE error', 'piEN', 'piEN error']:
                    continue
                # blend_parameters (a JSONField, where present) isn't a plain
                # scalar like the other fit parameters, and is shown as its
                # own row spanning the full width of the table
                if field.name == 'blend_parameters':
                    blend_parameters = getattr(instance, field.attname)
                    continue
                fields.append((field.name, field.verbose_name, getattr(instance, field.attname)))

            # chisq/BIC are on the parent EventModel, not the concrete
            # subclass, so they're not among local_fields above.
            for field_name in ('chisq', 'red_chisq', 'BIC', 'fit_method'):
                field = EventModel._meta.get_field(field_name)
                fields.append((field_name, field.verbose_name, getattr(base, field_name)))

            # Perdio
            # Include tau parameters only if the fit method is MCMC
            if getattr(base, 'fit_method') == 'MCMC':
                for field_name in ('tau', 'tau_threshold'):
                    field = EventModel._meta.get_field(field_name)
                    fields.append((field_name, field.verbose_name, getattr(base, field_name)))

            raw_values = {name: value for name, _, value in fields}
            # A "<name>_error" field gets folded into its base field's row
            # (as "value ± error") rather than shown as its own row below it.
            consumed_as_error = {
                name for name in raw_values
                if name.endswith('_error') and name[:-len('_error')] in raw_values
            }

            for field_name, verbose_name, value in fields:
                if field_name in consumed_as_error:
                    continue
                error_name = field_name + '_error'
                if error_name in raw_values:
                    display = (
                        f'{self._format_value(field_name, value)} ± '
                        f'{self._format_value(error_name, raw_values[error_name])}'
                    )
                else:
                    display = self._format_value(field_name, value)
                parameters.append((verbose_name, display, field_name))

        context['model_type'] = base.model_type
        context['parameters'] = parameters
        context['blend_parameters'] = blend_parameters
        context['corner_plot'] = base.corner_plot if base.corner_plot else None
        context['mcmc_chains_url'] = (
            reverse('eventmodels:mcmc-chains', kwargs={'pk': base.pk}) if base.mcmc_chains else None
        )
        return context


class EventModelMcmcChainsView(LoginRequiredMixin, View):
    """
    Downloads the MCMC chains of an EventModel, the .npy file saved when its fit was made. The file is
    sent by this view, read through the field's storage, rather than the browser being pointed at the
    file's URL, so that it works whichever storage the files are in (local disk now, a cloud bucket
    later, where the URL may not be one the browser can open or save under the file's name).
    Requires the user to be logged in.
    """

    def get(self, request, pk):
        model = get_object_or_404(EventModel, pk=pk)
        if not model.mcmc_chains:
            raise Http404('This model has no MCMC chains')

        try:
            file = model.mcmc_chains.open('rb')
        except FileNotFoundError:
            raise Http404('The file of MCMC chains is missing')

        return FileResponse(
            file, as_attachment=True, filename=posixpath.basename(model.mcmc_chains.name),
            content_type='application/octet-stream',
        )


class PSPLModelCreateView(LoginRequiredMixin, CreateView):
    """
    View provides a form to enable a user to manually enter the parameters of
    a Point-Source, Point-Lens microlensing model fit. Requires the user to be logged in.
    """
    template_name = 'custom_code/eventmodel_form.html'
    model = PSPLModel
    form_class = PSPLModelForm
    extra_context = {'model_type_label': 'PSPL'}

    def get_success_url(self):
        return reverse('eventmodels:list')

class FSPLModelCreateView(LoginRequiredMixin, CreateView):
    """
    View provides a form to enable a user to manually enter the parameters of
    a Finite-Source, Point-Lens microlensing model fit. Requires the user to be logged in.
    """
    template_name = 'custom_code/eventmodel_form.html'
    model = FSPLModel
    form_class = FSPLModelForm
    extra_context = {'model_type_label': 'FSPL'}

    def get_success_url(self):
        return reverse('eventmodels:list')

class WideBoundPlanetModelCreateView(LoginRequiredMixin, CreateView):
    """
    View provides a form to enable a user to manually enter the parameters of
    a wide-bound planet microlensing model fit. Requires the user to be logged in.
    """
    template_name = 'custom_code/eventmodel_form.html'
    model = WideBoundPlanetModel
    form_class = WideBoundPlanetModelForm
    extra_context = {'model_type_label': 'Wide bound planet'}

    def get_success_url(self):
        return reverse('eventmodels:list')

class DavenportFlareModelCreateView(LoginRequiredMixin, CreateView):
    """
    View provides a form to enable a user to manually enter the parameters of
    a Flare model fit. Requires the user to be logged in.
    """
    template_name = 'custom_code/eventmodel_form.html'
    model = DavenportFlareModel
    form_class = DavenportFlareModelForm
    extra_context = {'model_type_label': 'Flare'}

    def get_success_url(self):
        return reverse('eventmodels:list')


class PitkinFlareModelCreateView(LoginRequiredMixin, CreateView):
    """
    View provides a form to enable a user to manually enter the parameters of
    a Flare model fit. Requires the user to be logged in.
    """
    template_name = 'custom_code/eventmodel_form.html'
    model = PitkinFlareModel
    form_class = PitkinFlareModelForm
    extra_context = {'model_type_label': 'Flare'}

    def get_success_url(self):
        return reverse('eventmodels:list')

def _json_safe(value):
    """JSON has no NaN or infinity; a fit that failed can leave either in a float column."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _field_values(instance, exclude=()):
    """
    The values of an instance's own columns, keyed by field name. Relations are left
    out (the export nests the related rows instead), as are the named fields, and files
    (thumbnails, corner plots, MCMC chains), which are pictures and arrays, not parameters.
    """
    return {
        field.name: _json_safe(field.value_from_object(instance))
        for field in instance._meta.concrete_fields
        if not field.is_relation and not isinstance(field, models.FileField) and field.name not in exclude
    }


class TargetCutfileView(LoginRequiredMixin, HTMXTableViewMixin, FilterView):
    """
    This view enables a user to select EventModels of any of the model types
    (all of them by default) using min/max thresholds on each type's own
    parameters and on the parameters of the models' Events and Sources, and see
    the events that have matching models displayed as a list, with each event's
    best-fit model (that with the lowest chisq) and all of its current models.
    The query form can also be saved to, and reloaded from, a cutfile; a cutfile
    is stamped with a moment, and only finds models created up to then.
    Requires the user to be logged in.
    """
    template_name = 'custom_code/target_cutfile_list.html'
    paginate_by = 20
    strict = False
    model = EventModel
    filterset_class = CutfileFilterSet
    table_class = CutfileTable

    ordering = ['-created_at']

    # Query parameters that shape the results page, rather than selecting what's in it
    NON_CRITERIA_PARAMS = ('export', 'sort', 'page')

    def get_table_data(self):
        """
        The table has a row for each event that has a model the search selected (whose best-fit model,
        which isn't necessarily one of those, is added), newest first unless sorted otherwise.
        """
        found = self.object_list.order_by().filter(event__isnull=False)
        events = Event.objects.filter(pk__in=found.values('event')).select_related('target')
        events = annotate_best_model(events, self.filterset.cutoff)
        return events.order_by('-start_time', '-pk')

    def attach_models(self, events):
        """
        Gives each of the events (those on the page of results) the list of all its current models, for
        the results to open out to show: best-fit first, then by chisq, and those that the search
        selected marked as such. Any model of an event is shown, and not only those that were selected
        (which are of the types searched, and meet the thresholds for them), as the events are
        selected by their models but are of all of them.
        """
        ids = [event.pk for event in events]
        models = current_models(EventModel.objects.filter(event__in=ids), self.filterset.cutoff)
        models = models.order_by(models_by_chisq(), 'pk')
        selected = set(self.object_list.filter(event__in=ids).values_list('pk', flat=True))

        shown = {event.pk: [] for event in events}
        for model in models:
            shown[model.event_id].append({
                'pk': model.pk, 'model_type': model.model_type, 'chisq': model.chisq, 'BIC': model.BIC,
                'selected': model.pk in selected,
                # The first with a chisq is the best-fit, as annotate_best_model has it
                'best': model.chisq is not None and not any(m['best'] for m in shown[model.event_id]),
            })
        for event in events:
            event.models_shown = shown[event.pk]

    def get(self, request, *args, **kwargs):
        if request.GET.get('export') == 'json':
            return self.export_json()
        return super().get(request, *args, **kwargs)

    def export_json(self):
        """
        Downloads the parameters of every model the current search selects (not just the
        page on show), each with those of its Event and Source, as a JSON file.

        :returns: the JSON file as an attachment
        :rtype: JsonResponse
        """
        filterset = self.get_filterset(self.get_filterset_class())
        model_types = filterset.selected_model_types

        # The search selects EventModel rows; each type's own parameters live on its subclass
        # table, so go back to that, a type at a time, then put them in the table's order.
        found = filterset.qs
        models = []
        for model_type in model_types:
            model_class = MODEL_TYPE_CLASSES[model_type.db_value]
            models.extend(model_class.objects
                          .filter(pk__in=found.filter(model_type=model_type.db_value).values('pk'))
                          .select_related('event__target'))
        models.sort(key=lambda model: (model.created_at, model.pk), reverse=True)

        # The source diagnostics given are from the most recent entry, up to the timestamp of the cutfile
        diagnostics = latest_diagnostics_by_target(
            {model.event.target_id for model in models if model.event and model.event.target_id},
            filterset.cutoff,
        )

        # And the event diagnostics from the latest modeling of each event completed by then
        event_diagnostics = latest_event_diagnostics_by_event(
            {model.event_id for model in models if model.event_id}, filterset.cutoff
        )

        def event_values(event):
            values = _field_values(event, exclude=('thumbnail',))
            entry = event_diagnostics.get(event.pk)
            if entry:
                values.update(_field_values(entry, exclude=('id', 'created_at')))
            return values

        def modeling_process(event):
            entry = event_diagnostics.get(event.pk)
            if not entry:
                return None
            process = entry.process
            return {'id': process.pk, 'completed_at': _json_safe(process.completed_at),
                    'code_version': process.code_version}

        def source_values(target):
            entry = diagnostics.get(target.pk)
            values = {'id': target.pk, 'name': target.name}
            for param in CUTFILE_SOURCE_PARAMS:
                holder = entry if param.name in DIAGNOSTIC_FIELDS else target
                values[param.name] = _json_safe(getattr(holder, param.name, None))
            return values

        results = []
        for model in models:
            event, target = model.event, model.event.target if model.event else None
            results.append({
                'source': source_values(target) if target else None,
                'event': event_values(event) if event else None,
                'modeling_process': modeling_process(event) if event else None,
                'model': _field_values(model, exclude=('corner_plot', 'eventmodel_ptr')),
            })

        data = {
            'generated_at': timezone.now(),
            'model_types': [model_type.slug for model_type in model_types],
            'as_of': filterset.cutoff,
            'criteria': self.criteria(),
            'count': len(results),
            'results': results,
        }
        response = JsonResponse(data, encoder=DjangoJSONEncoder, json_dumps_params={'indent': 2})
        response['Content-Disposition'] = 'attachment; filename="cutfile_results.json"'
        return response

    def criteria(self):
        """The search criteria in the request: parameter name -> value, leaving out unset ones."""
        return {name: value for name, value in self.request.GET.items()
                if value != '' and name not in self.NON_CRITERIA_PARAMS and name not in ('model_type', 'as_of')}

    def get_context_data(self, *args, **kwargs):
        """
        Adds the query form's layout, which tab the page should open on, and a
        flag asking the table to show the number of models found.

        :returns: context dictionary
        :rtype: dict
        """
        context = super().get_context_data(*args, **kwargs)
        context['show_record_count'] = True
        context['count_label'] = 'event'
        table = context['table']
        if table.page is not None:
            self.attach_models(list(table.page.object_list.data))
        # The view's own paginator is of the models that were found, and the table's of the events
        context['record_count'] = table.paginator.count if table.paginator is not None else 0
        context['cutfile_layout'] = context['filter'].layout()
        context['as_of'] = context['filter'].cutoff
        context['searched_at'] = timezone.now().isoformat()
        # Whether alerts are being ingested now: what is found may be incomplete, and change
        context.update(running_ingests_context())
        # For the user to put on a cutfile they save, if they choose to: the name stays on the page until then
        context['author_name'] = self.request.user.get_full_name().strip()
        export_params = self.request.GET.copy()
        for name in self.NON_CRITERIA_PARAMS:
            export_params.pop(name, None)
        export_params.setlist('model_type', [mt.slug for mt in context['filter'].selected_model_types])
        export_params['export'] = 'json'
        context['export_url'] = '?' + export_params.urlencode()
        context['initial_tab'] = 'results' if self.request.GET else 'query'

        return context


class TargetPhotometryTabView(LoginRequiredMixin, TemplateView):
    """
    Renders the Photometry tab's content for TargetDetailView, loaded via
    HTMX (hx-trigger="load") rather than whenever the page loads
    """
    template_name = 'custom_code/partials/target_photometry_tab.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['target'] = get_object_or_404(Target, pk=self.request.GET.get('target'))
        return context


class TargetPhotometryPlotView(LoginRequiredMixin, TemplateView):
    """
    Render the lightcurve plot for a target as an HTMX fragment
    independent from the raw data table to avoid blocking the page load
    """
    template_name = 'custom_code/partials/photometry_plot.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['target'] = get_object_or_404(Target, pk=self.request.GET.get('target'))
        return context


class TargetPhotometryDataView(LoginRequiredMixin, TemplateView):
    """
    Renders one page of a target's raw photometry data table.
    """
    template_name = 'custom_code/partials/photometry_datalist_page.html'
    paginate_by = 10

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        target = get_object_or_404(Target, pk=self.request.GET.get('target'))

        photometry = PhotometryReducedDatum.objects.filter(target=target).order_by('-timestamp')
        if not settings.TARGET_PERMISSIONS_ONLY:
            photometry = get_objects_for_user(
                self.request.user, 'tom_dataproducts.view_photometryreduceddatum', klass=photometry,
            )

        paginator = Paginator(photometry, self.paginate_by)
        page_obj = paginator.get_page(self.request.GET.get('phot_page'))

        # Load the parameters to match the table columns
        data = []
        for reduced_datum in page_obj:
            rd_data = {
                'id': reduced_datum.pk,
                'timestamp': reduced_datum.timestamp,
                'source': reduced_datum.source_name,
                'filter': reduced_datum.bandpass,
                'telescope': reduced_datum.telescope,
            }
            if reduced_datum.limit is not None:
                rd_data['magnitude'] = reduced_datum.limit
                rd_data['limit'] = True
                rd_data['error'] = reduced_datum.brightness_error or ''
            else:
                rd_data['magnitude'] = reduced_datum.brightness
                rd_data['limit'] = False
                rd_data['error'] = reduced_datum.brightness_error or ''
            data.append(rd_data)

        initial = {
            'submitter': self.request.user,
            'target': target,
            'data_type': 'photometry',
            'share_title': f"Updated data for {target.name} from {getattr(settings, 'TOM_NAME', 'TOM Toolkit')}.",
        }
        form = DataShareForm(initial=initial)
        form.fields['data_type'].widget = forms.HiddenInput()

        context.update({
            'data': data,
            'target': target,
            'page_obj': page_obj,
            'target_data_share_form': form,
            'sharing_destinations': form.fields['share_destination'].choices,
        })
        return context
