import re
from dataclasses import dataclass

from django import forms
from django.db import models
from django.db.models import CharField, F, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.http import QueryDict
from crispy_forms.layout import Layout, Row, Column

import django_filters
from django_filters.constants import EMPTY_VALUES

from tom_common.htmx_table import HTMXTableFilterSet
from tom_targets.filters import TargetFilterSet

from .models import RGESAlert, Event, EventModel, SourceDiagnostics, EventDiagnostics, ModelingProcess
from .target_models import RogueTarget


def remove_field_from_layout(container, field_name):
    """
    Remove a field from a crispy forms layout, along with any row or column it leaves empty.
    """
    kept = []
    for item in container.fields:
        if item == field_name:
            continue
        if hasattr(item, 'fields'):
            remove_field_from_layout(item, field_name)
            if not item.fields:
                continue
        kept.append(item)
    container.fields = kept


def classification_choices():
    """
    The classifications there are, for a menu: the values in the source diagnostics. (From all the
    entries, rather than only each source's latest: it's a menu of what a source can be classified
    as, and for a classification that no source has any more, choosing it finds none.)
    """
    classifications = (
        SourceDiagnostics.objects.exclude(classification='')
        .order_by('classification').values_list('classification', flat=True).distinct()
    )
    return [(classification, classification) for classification in classifications]


def find_row_with(container, field_name):
    """
    The crispy forms row (a layout object whose items are columns) that has a column for the field,
    or None.
    """
    for item in container.fields:
        if not hasattr(item, 'fields'):
            continue
        if any(hasattr(column, 'fields') and field_name in column.fields for column in item.fields):
            return item
        found = find_row_with(item, field_name)
        if found is not None:
            return found
    return None

# A plain decimal number, such as a coordinate in degrees: 268, -29.33, .5
NUMBER = re.compile(r'^[+-]?(\d+\.?\d*|\.\d+)$')


class RogueTargetFilterSet(TargetFilterSet):
    """
    The filters of the target list.
    """

    # Search on source classification, based on the latest entry in the SourceDiagnostics
    classification = django_filters.ChoiceFilter(
        choices=classification_choices,
        method='filter_classification',
        label='Type',
        widget=forms.Select(attrs={
            'hx-get': "",  # triggered GET goes to the source URL by default
            'hx-trigger': "change",  # make the AJAX call when the selection changes
            'hx-target': "div.table-container",
            'hx-swap': "innerHTML",
            'hx-indicator': ".progress",
            'hx-include': "closest form",  # include the other filters in this FilterSet
        }),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters['target_cone_search'].label = 'Cone Search'
        self.filters['targetlist__name'].label = 'Group'

    def general_search(self, queryset, name, value):
        """
        The general search box: sources where the text is in the name, an alias, or the RA or Dec in
        degrees, as the table shows them (266.89 is in 266.8993392941, and 267 isn't).

        The text of a coordinate has no trailing zero (an RA of 268 is "268"), so a number typed
        with one (268.0) also finds the coordinates that are that number.
        """
        if not value:
            return queryset
        value = value.strip()
        q_set = (
            Q(name__icontains=value) | Q(aliases__name__icontains=value)
            | Q(ra_text__icontains=value) | Q(dec_text__icontains=value)
        )
        if NUMBER.match(value):
            number = float(value)
            q_set |= Q(ra=number) | Q(dec=number)

        return queryset.annotate(
            ra_text=Cast('ra', CharField()), dec_text=Cast('dec', CharField())
        ).filter(q_set).distinct()

    def filter_classification(self, queryset, name, value):
        """The sources whose latest source diagnostics classify them as the value"""
        if not value:
            return queryset
        return queryset.annotate(
            latest_classification=latest_diagnostic('classification', target='pk')
        ).filter(latest_classification=value)

    @property
    def form(self):
        if not hasattr(self, '_form'):
            super().form
            layout = self._form.helper.layout
            remove_field_from_layout(layout, 'cone_search')

            # Cone search form
            menus = find_row_with(layout, 'type')
            if menus is not None and find_row_with(layout, 'target_cone_search') is not None:
                remove_field_from_layout(layout, 'target_cone_search')
                menus.fields.append(Column('target_cone_search', css_class='form-group col-md-6'))
                menus.css_class = ((menus.css_class or '') + ' g-2').strip()

            # The classification menu where the toolkit's type menu is
            for column in (menus.fields if menus is not None else []):
                column.fields = ['classification' if name == 'type' else name for name in column.fields]
        return self._form

    def filter_cone_search(self, queryset, name, value):
        """
        As the toolkit's, but a value that isn't a cone search (a target's name with no radius, say)
        finds nothing, rather than being an error, as does the name of a target that isn't there.
        """
        try:
            return super().filter_cone_search(queryset, name, value)
        except (ValueError, TypeError):
            return queryset.none()


class RGESAlertFilterSet(HTMXTableFilterSet):
    """
    Filters available for RGESAlert objects:
        - roman_id: Filter by the Roman Space Telescope alert identifier.
        - target: Filter by the associated Target.
        - alert_classification: Filter by the alert's classification.
        - query: General search across roman_id, classification, origin, and the
          associated target's name/aliases.
    """

    @property
    def form(self):
        """
        Override to show only the general search field. The base implementation
        auto-generates an "Advanced" panel from Meta.fields, but those fields
        aren't wired up for HTMX the way ``query`` is, so they don't do anything
        when changed. Rather than fix that plumbing, the panel is dropped here.
        """
        if not hasattr(self, '_form'):
            self._form = super().form
            self._form.helper.layout = Layout(
                Row(Column('query', css_class='form-group col-md-3')),
            )
        return self._form

    def general_search(self, queryset, name, value):
        """
        Search alerts by Roman ID, classification, origin, or the associated
        target's name/aliases.
        """
        if not value:
            return queryset

        q_set = (
            Q(roman_id__icontains=value)
            | Q(alert_classification__icontains=value)
            | Q(alert_origin__icontains=value)
            | Q(target__name__icontains=value)
            | Q(target__aliases__name__icontains=value)
        )
        return queryset.filter(q_set).distinct()

    class Meta:
        model = RGESAlert
        fields = ['roman_id', 'event', 'alert_classification']

class EventFilterSet(HTMXTableFilterSet):
    """
    Filters for Event objects relating to the given target
    """

    def general_search(self, queryset, name, value):
        """
        Search every field of the Event for the value, as the base implementation does, plus the
        source's name and aliases, and the moving object found near the event.

        The base implementation can't be used as it is: it tries a text lookup on each of the
        model's fields except the forward relations, and so on the reverse ones too (an Event's
        models and alerts), which don't support text lookups and raise a FieldError.
        """
        if not value:
            return queryset

        # The moving object is among the diagnostics of the latest modeling of each event
        queryset = queryset.annotate(
            found_moving_object=latest_event_diagnostic('nearest_moving_object')
        )
        q_set = (Q(target__name__icontains=value) | Q(target__aliases__name__icontains=value)
                 | Q(found_moving_object__icontains=value))
        for field in Event._meta.get_fields():
            if field.concrete and not field.is_relation:
                q_set |= Q(**{f'{field.name}__icontains': value})
        return queryset.filter(q_set).distinct()

    class Meta:
        model = Event
        fields = [
            'event_id', 'start_time', 'duration'
        ]

class EventModelFilterSet(HTMXTableFilterSet):
    """
    Filters for the shared base table of EventModel objects
        - target: Filter by the associated Target (reached via event.target).
        - model_type: Filter by the model's type.
        - query: General search across target and model_type.
    """

    target = django_filters.ModelChoiceFilter(
        field_name='event__target',
        queryset=RogueTarget.objects.all(),
        label='Target',
    )

    @property
    def form(self):
        """
        Simplified version of the TOM Toolkit's HTMX search form.
        """
        if not hasattr(self, '_form'):
            self._form = super().form
            self._form.helper.layout = Layout(
                Row(Column('query', css_class='form-group col-md-3')),
            )
        return self._form

    def general_search(self, queryset, name, value):
        """
        General search of target_name and model_type
        """
        if not value:
            return queryset

        q_set = (
            Q(event__target__name__icontains=value)
            | Q(event__target__aliases__name__icontains=value)
            | Q(model_type__icontains=value)
        )
        return queryset.filter(q_set).distinct()

    class Meta:
        model = EventModel
        fields = ['model_type']


@dataclass(frozen=True)
class CutfileParam:
    """
    One searchable parameter: a min/max pair ('number'), a range of dates ('date': a first and last
    day, both included, which the same min/max names are used for), a contains-match ('text') or
    one of a few values ('choice': chosen from a menu of the choices).
    """
    name: str    # model field name
    label: str
    kind: str = 'number'
    choices: tuple = ()
    limits: tuple = ()    # (lowest, highest) value that can be searched for, if a number has limits


@dataclass(frozen=True)
class CutfileModelType:
    """One of the EventModel types selectable in the cutfile query form."""
    slug: str        # A value of the form's model_type field (and the type's filter-name prefix)
    label: str
    db_value: str    # The matching EventModel.model_type value
    accessor: str    # Lookup from EventModel to this type's subclass table
    params: tuple    # Parameters specific to this type


def _number(name, label):
    return CutfileParam(name, label)


def _probability(name, label):
    return CutfileParam(name, label, limits=(0, 1))


def _text(name, label):
    return CutfileParam(name, label, kind='text')


# Source parameters
CUTFILE_SOURCE_PARAMS = (
    _number('ra', 'RA [deg]'),
    _number('dec', 'Dec [deg]'),
    _number('baseline_magnitude', 'Baseline mag'),
    _text('nearest_flare_star', 'Nearest flare star'),
    _number('angular_separation_flare_star', 'Flare star separation [deg]'),
    _text('nearest_variable_star', 'Nearest variable star'),
    _number('angular_separation_variable', 'Variable star separation [deg]'),
    _text('nearest_variable_type', 'Nearest variable type'),
    _number('max_peak_periodogram', 'Max peak periodogram'),
    _number('period', 'Period [d]'),
    _probability('p_includes_ffp', 'P(inc FFP)'),
    _probability('p_includes_flares', 'P(inc flares)'),
    _probability('p_ffp_versus_flare', 'P(FFP vs flare)'),
    CutfileParam('nothing_found', 'EncRoman nothing found', kind='choice', choices=('True', 'False')),
)

# The source parameters held in the SourceDiagnostics table rather than on the target.
# A target has a series of diagnostics, each made at some time; a cutfile uses the latest one
# before the date of the cutfile.
DIAGNOSTIC_FIELDS = {
    field.name for field in SourceDiagnostics._meta.concrete_fields
} - {'id', 'target', 'created_at', 'updated_at'}

# SourceDiagnostics, most recently created first
LATEST_FIRST = ('-created_at', '-pk')


def diagnostic_alias(field):
    """The name of the annotation holding the latest value of a SourceDiagnostics field"""
    return f'latest_{field}'


def event_diagnostic_alias(field):
    """The name of the annotation holding the latest value of an EventDiagnostics field"""
    return f'latest_event_{field}'


def latest_diagnostic(field, as_of=None, target='event__target'):
    """
    A subquery for the value of a SourceDiagnostics field in the most recently created entry
    for a target: that of the EventModel it's used on (as the lookup 'event__target', which is what
    this is for by default), or the target itself, used on a queryset of targets, with target='pk'.
    Entries created after as_of, if given, are passed over: a cutfile finds what was known when it
    was made, so that running it again after the diagnostics have been revised gives the same
    models. NULL if the target has no such entry.
    """
    entries = SourceDiagnostics.objects.filter(target=OuterRef(target))
    if as_of is not None:
        entries = entries.filter(created_at__lte=as_of)
    return Subquery(entries.order_by(*LATEST_FIRST).values(field)[:1])


def latest_diagnostics_by_target(target_ids, as_of=None):
    """The most recently created SourceDiagnostics (up to as_of, if given) of each target, by target ID"""
    entries = SourceDiagnostics.objects.filter(target__in=target_ids)
    if as_of is not None:
        entries = entries.filter(created_at__lte=as_of)
    latest = {}
    for entry in entries.order_by(*LATEST_FIRST):
        latest.setdefault(entry.target_id, entry)
    return latest


# The event diagnostics, held in EventDiagnostics: one row for each modeling process of an event.
EVENT_DIAGNOSTIC_FIELDS = [
    field.name for field in EventDiagnostics._meta.concrete_fields
    if field.name not in ('id', 'process', 'created_at')
]


def latest_completed_process(as_of=None, event='event'):
    """
    A subquery for the modeling process whose results count as an event's current ones: its most
    recently completed (see latest_event_diagnostics), for the event given by the lookup `event`
    ('event' on a queryset of EventModels, the default, or 'pk' on one of events). NULL if there is
    none.
    """
    processes = ModelingProcess.objects.filter(
        event=OuterRef(event), status=ModelingProcess.ProcessStatus.complete, completed_at__isnull=False,
    )
    if as_of is not None:
        processes = processes.filter(completed_at__lte=as_of)
    return Subquery(processes.order_by('-completed_at', '-pk').values('pk')[:1])


def current_models(queryset, as_of=None):
    """
    The EventModels in a queryset that are the current ones of their event: those made by its latest
    completed modeling process, as of the moment given if there is one. An event is modeled again as
    its data accumulates, each time making a full set of models of its own; the earlier sets are kept
    so that a cutfile can be run again as it was, but aren't the ones to show, and neither are those
    of a process still running or one that failed part way. A model from no process (one whose event
    is gone, say) isn't any event's current model.
    """
    return queryset.filter(process=latest_completed_process(as_of))


# What the best model of an event is annotated as (see annotate_best_model): attribute -> EventModel field
BEST_MODEL_FIELDS = {
    'best_model_pk': 'pk', 'best_model_type': 'model_type', 'best_chisq': 'chisq', 'best_BIC': 'BIC',
}


def models_by_chisq():
    """An ordering of EventModels with the lowest chisq first, and those with none last"""
    return F('chisq').asc(nulls_last=True)


def annotate_best_model(queryset, as_of=None):
    """
    A queryset of events, each with its best-fit model's type, chisq and BIC as attributes (named in
    BEST_MODEL_FIELDS), so that tables can show them and sort on them. The best-fit model is the one
    with the lowest chisq of the event's current models (see current_models): a model with no chisq
    can't be compared, so isn't one, and the earliest made is taken of equals. NULL for an event that
    has no model to take.
    """
    best = current_models(EventModel.objects.filter(event=OuterRef('pk')), as_of)
    best = best.exclude(chisq=None).order_by(models_by_chisq(), 'pk')
    return queryset.annotate(**{
        name: Subquery(best.values(field)[:1]) for name, field in BEST_MODEL_FIELDS.items()
    })


def latest_event_diagnostics(as_of=None):
    """
    The EventDiagnostics that count as an event's current ones: those of its most recently completed
    modeling process, as of the moment given if there is one. A process that is still running, or
    failed, has no diagnostics that can be relied on, so isn't counted. A cutfile uses the diagnostics
    as of the moment it was made, so that running it again after the events have been refit gives
    the same answer.
    """
    entries = EventDiagnostics.objects.filter(
        process__status=ModelingProcess.ProcessStatus.complete,
        process__completed_at__isnull=False,
    )
    if as_of is not None:
        entries = entries.filter(process__completed_at__lte=as_of)
    return entries.order_by('-process__completed_at', '-process_id')


def latest_event_diagnostic(field, as_of=None, event='pk'):
    """
    A subquery for the value of an EventDiagnostics field in an event's latest diagnostics (see
    latest_event_diagnostics), for the event given by the lookup `event`: 'pk' on a queryset of
    events, the default, or 'event' on one of EventModels. NULL if the event has no such diagnostics.
    """
    entries = latest_event_diagnostics(as_of).filter(process__event=OuterRef(event))
    return Subquery(entries.values(field)[:1])


def annotate_event_diagnostics(queryset, fields=None, as_of=None):
    """
    A queryset of events, each with its latest diagnostics as attributes (named as the
    EventDiagnostics fields) so that tables and filters can use them as they would model fields.
    """
    return queryset.annotate(**{
        name: latest_event_diagnostic(name, as_of) for name in (fields or EVENT_DIAGNOSTIC_FIELDS)
    })


def latest_event_diagnostics_by_event(event_ids, as_of=None):
    """The latest EventDiagnostics (see latest_event_diagnostics) of each event, by event ID"""
    latest = {}
    entries = latest_event_diagnostics(as_of).filter(process__event__in=event_ids).select_related('process')
    for entry in entries:
        latest.setdefault(entry.process.event_id, entry)
    return latest


# Event parameters, excluding the target and thumbnail image attribute
_EVENT_EXCLUDED_FIELDS = {'id', 'target', 'thumbnail'}
_EVENT_PARAM_LABELS = {
    'event_id': 'Event ID',
    'start_time': 'Start time [JD]',
    'duration': 'Duration [d]',
    'created_at': 'Event created',
    'updated_at': 'Event last updated',
    'peak_mag': 'Peak mag',
    'time_to_second_peak': 'Time to 2nd peak [d]',
    'second_peak_mag': '2nd peak mag',
    'coverage_fraction': 'Coverage fraction',
    'symmetry': 'Symmetry',
    'Npoint_above_3sigma': 'N points > 3σ',
    'delta_chi2_PSPL': 'Δχ² PSPL',
    'delta_BIC_PSPL': 'ΔBIC PSPL',
    'delta_chi2_FSPL': 'Δχ² FSPL',
    'delta_BIC_FSPL': 'ΔBIC FSPL',
    'delta_chi2_PSPL_bestflare': 'Δχ² PSPL best flare',
    'delta_BIC_PSPL_bestflare': 'ΔBIC PSPL best flare',
    'delta_chi2_FSPL_bestflare': 'Δχ² FSPL best flare',
    'delta_BIC_FSPL_bestflare': 'ΔBIC FSPL best flare',
    'DIA_centroid_shift': 'DIA centroid shift',
    'PSF_centroid_shift': 'PSF centroid shift',
    'Nlinked_events': 'N linked events',
    'nearest_moving_object': 'Nearest moving object',
    'angular_separation_moving_object': 'Moving object separation [arcsec]',
    'frac_below_baseline': 'Frac below baseline',
    'max_excursion_below_baseline': 'Max excursion below baseline',
    'p_includes_ffp': 'P(inc FFP)',
    'p_includes_flares': 'P(inc flares)',
    'p_ffp_versus_flare': 'P(FFP vs flare)',
    'nothing_found': 'EncRoman nothing found'
}


# The event parameters that have only a few values, which are chosen from a menu. They are the names of
# the best microlensing and flare models, as made by calc_mulens_diagnostics and calc_flare_diagnostics
# (diagnostics.py) from the model type: its name without the word 'microlensing' or 'flare'.
def _model_names(word, *model_types):
    return tuple(str(model_type.value).replace(word, '').strip() for model_type in model_types)


_EVENT_PARAM_CHOICES = {
    'bestmulens_model_type': _model_names(
        'microlensing', EventModel.ModelTypes.pspl, EventModel.ModelTypes.fspl),
    'bestflare_model_type': _model_names(
        'flare', EventModel.ModelTypes.davenport_flare, EventModel.ModelTypes.pitkin_flare),
}


def _param_kind(field):
    """How a model field is searched: by a range of dates, a range of numbers or the text it contains"""
    if isinstance(field, (models.DateTimeField, models.DateField)):
        return 'date'
    return 'text' if isinstance(field, models.CharField) else 'number'


def _event_params():
    """The parameters of an event, which are its own and those of its latest diagnostics"""
    params = []
    for field in Event._meta.get_fields():
        if not field.concrete or field.name in _EVENT_EXCLUDED_FIELDS:
            continue
        kind = _param_kind(field)
        params.append(CutfileParam(field.name, _EVENT_PARAM_LABELS.get(field.name, field.name), kind))
    for name in EVENT_DIAGNOSTIC_FIELDS:
        kind = _param_kind(EventDiagnostics._meta.get_field(name))
        choices = _EVENT_PARAM_CHOICES.get(name, ())
        params.append(CutfileParam(name, _EVENT_PARAM_LABELS.get(name, name), 'choice' if choices else kind,
                                   choices))
    return tuple(params)


CUTFILE_EVENT_PARAMS = _event_params()

# EventModel parameters common to all model types
CUTFILE_MODEL_PARAMS = (
    _number('chisq', 'χ²'),
    _number('red_chisq', 'Reduced χ²'),
    _number('BIC', 'BIC'),
    _number('tau', 'MCMC autocorrelation time τ'),
    _number('tau_threshold', 'τ convergence threshold'),
    _text('fit_method', 'Fit method'),
)

CUTFILE_MODEL_TYPES = (
    CutfileModelType('pspl', 'PSPL microlensing', EventModel.ModelTypes.pspl, 'psplmodel', (
        _number('t0', 't0 [JD]'), _number('u0', 'u0'), _number('tE', 'tE [d]'),
        _number('piEN', 'piEN'), _number('piEE', 'piEE'), _number('A', 'Peak magnification A'),
    )),
    CutfileModelType('fspl', 'FSPL microlensing', EventModel.ModelTypes.fspl, 'fsplmodel', (
        _number('t0', 't0 [JD]'), _number('u0', 'u0'), _number('tE', 'tE [d]'), _number('rho', 'rho'),
        _number('piEN', 'piEN'), _number('piEE', 'piEE'), _number('A', 'Peak magnification A'),
    )),
    CutfileModelType('davenport_flare', 'Davenport flare', EventModel.ModelTypes.davenport_flare,
                     'davenportflaremodel', (
        _number('t_peak', 'Time of peak [JD]'), _number('peak_amplitude', 'Peak amplitude'),
        _number('t_FWHM', 't_FWHM [d]'),
    )),
    CutfileModelType('pitkin_flare', 'Pitkin flare', EventModel.ModelTypes.pitkin_flare,
                     'pitkinflaremodel', (
        _number('t_peak', 'Time of peak [JD]'), _number('peak_amplitude', 'Peak amplitude'),
        _number('tau_gaussian_rise', 'tau_gaussian_rise [d]'),
        _number('tau_exponential_decay', 'tau_exponential_decay [d]'),
    )),
    # Straight line and Baseline fits share a table (StraightLineModel), and so their
    # parameters; EventModel.model_type tells them apart, which each type here selects on.
    CutfileModelType('straight_line', 'Straight line', EventModel.ModelTypes.straightline,
                     'straightlinemodel', (
        _number('gradient', 'Gradient [mag/d]'), _number('intercept', 'Intercept at JD 0 [mag]'),
    )),
    CutfileModelType('baseline', 'Baseline', EventModel.ModelTypes.baseline,
                     'straightlinemodel', (
        _number('gradient', 'Gradient [mag/d]'), _number('intercept', 'Intercept at JD 0 [mag]'),
    )),
)
CUTFILE_MODEL_TYPES_BY_SLUG = {mt.slug: mt for mt in CUTFILE_MODEL_TYPES}

_INPUT_CLASS = 'form-control form-control-sm'


def _param_filters(group, lookup_prefix, params):
    """
    Build the filters for one group of parameters.
    """
    filters = {}
    for param in params:
        path = lookup_prefix + param.name

        # A parameter held in SourceDiagnostics (of a source), or in EventDiagnostics (of an event),
        # is filtered on an annotation of the latest entry's value, which the filter set adds when
        # the filter is used (it alone knows the cutfile's moment). The filter is tagged with the
        # field to annotate, and which kind it is.
        diagnostic_field = None
        if group == 'source' and param.name in DIAGNOSTIC_FIELDS:
            diagnostic_field, path = param.name, diagnostic_alias(param.name)
        elif group == 'event' and param.name in EVENT_DIAGNOSTIC_FIELDS:
            diagnostic_field, path = param.name, event_diagnostic_alias(param.name)

        if param.kind == 'text':
            new = {f'{group}_{param.name}': django_filters.CharFilter(
                field_name=path, lookup_expr='icontains', label=param.label,
                widget=forms.TextInput(attrs={'class': _INPUT_CLASS, 'aria-label': param.label}),
            )}
        elif param.kind == 'choice':
            new = {f'{group}_{param.name}': django_filters.ChoiceFilter(
                field_name=path, lookup_expr='exact', label=param.label,
                choices=[(choice, choice) for choice in param.choices], empty_label='Any',
                widget=forms.Select(attrs={'class': 'form-select form-select-sm', 'aria-label': param.label}),
            )}
        elif param.kind == 'date':
            # Whole days, in the time zone of the site (a time of day is of no use to someone choosing
            # a date): from the start of the first to the end of the last
            new = {}
            for bound, lookup_expr, word in (('min', 'date__gte', 'from'), ('max', 'date__lte', 'to')):
                new[f'{group}_{param.name}_{bound}'] = django_filters.DateFilter(
                    field_name=path, lookup_expr=lookup_expr, label=f'{param.label} {word}',
                    widget=forms.DateInput(format='%Y-%m-%d', attrs={
                        'type': 'date', 'class': _INPUT_CLASS,
                        'aria-label': f'{param.label} {word}', 'title': f'{param.label}: {word}',
                    }),
                )
        else:
            new = {}
            # The form field refuses values outside the limits, and gives them to its input
            limits = dict(zip(('min_value', 'max_value'), param.limits))
            for bound, lookup_expr in (('min', 'gte'), ('max', 'lte')):
                new[f'{group}_{param.name}_{bound}'] = django_filters.NumberFilter(
                    field_name=path, lookup_expr=lookup_expr, label=f'{param.label} {bound}', **limits,
                    widget=forms.NumberInput(attrs={
                        'class': _INPUT_CLASS, 'step': 'any', 'placeholder': bound,
                        'aria-label': f'{param.label} {bound}',
                    }),
                )
        for filter_ in new.values():
            filter_.diagnostic_field = diagnostic_field
            filter_.diagnostic_group = group
        filters.update(new)

    for filter_ in filters.values():
        filter_.cutfile_group = group
    return filters


def _build_cutfile_filters():
    filters = {}
    filters.update(_param_filters('source', 'event__target__', CUTFILE_SOURCE_PARAMS))
    filters.update(_param_filters('event', 'event__', CUTFILE_EVENT_PARAMS))
    filters.update(_param_filters('model', '', CUTFILE_MODEL_PARAMS))
    for model_type in CUTFILE_MODEL_TYPES:
        filters.update(_param_filters(model_type.slug, model_type.accessor + '__', model_type.params))
    return filters


class _CutfileFilterSetBase(HTMXTableFilterSet):
    """
    Selects EventModels of any of the types the form using all available diagnostic
    parameters.  Model-specific criteria only apply to models of that type.
    """

    query = django_filters.CharFilter(
        method='general_search', label='Target name',
        widget=forms.TextInput(attrs={
            'class': _INPUT_CLASS, 'placeholder': 'Name or alias contains...',
            'aria-label': 'Target name or alias',
        }),
    )
    target = django_filters.ModelChoiceFilter(
        field_name='event__target',
        queryset=RogueTarget.objects.all(),
        label='Target',
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )
    # Model type checkboxes
    model_type = django_filters.MultipleChoiceFilter(
        choices=[(mt.slug, mt.label) for mt in CUTFILE_MODEL_TYPES],
        method='filter_model_types', widget=forms.CheckboxSelectMultiple,
    )

    # In order to keep the results reproducible, what is found is as it was at this moment: of each
    # event, the models and diagnostics of its latest modeling completed by then (see current_models).
    # So this filter selects nothing itself: filter_queryset uses its value (the cutoff).
    as_of = django_filters.IsoDateTimeFilter(
        method='as_of_is_applied_by_filter_queryset', widget=forms.HiddenInput,
    )

    def as_of_is_applied_by_filter_queryset(self, queryset, name, value):
        return queryset

    def __init__(self, data=None, *args, **kwargs):
        data = QueryDict(mutable=True) if data is None else data.copy()
        requested = set(data.getlist('model_type'))
        slugs = [mt.slug for mt in CUTFILE_MODEL_TYPES if mt.slug in requested]
        data.setlist('model_type', slugs or [mt.slug for mt in CUTFILE_MODEL_TYPES])
        super().__init__(data, *args, **kwargs)

    @property
    def selected_model_types(self):
        """The model types searched, in the order of CUTFILE_MODEL_TYPES."""
        slugs = self.data.getlist('model_type')
        return [mt for mt in CUTFILE_MODEL_TYPES if mt.slug in slugs]

    @property
    def cutoff(self):
        """The moment the search is limited to (a datetime), or None for no limit."""
        self.form.is_valid()
        return self.form.cleaned_data.get('as_of')

    def general_search(self, queryset, name, value):
        if not value:
            return queryset
        q_set = Q(event__target__name__icontains=value) | Q(event__target__aliases__name__icontains=value)
        return queryset.filter(q_set).distinct()

    def with_latest_diagnostic(self, queryset, filter_, value):
        """
        For a filter on a source or event diagnostic that has a value, annotates the queryset with
        the latest entry's value of it, up to the cutfile's moment, for the filter to apply to.
        """
        field = getattr(filter_, 'diagnostic_field', None)
        if field is None or value in EMPTY_VALUES:
            return queryset
        if filter_.diagnostic_group == 'event':
            alias = event_diagnostic_alias(field)
            latest = latest_event_diagnostic(field, self.cutoff, event='event')
        else:
            alias = diagnostic_alias(field)
            latest = latest_diagnostic(field, self.cutoff)
        if alias in queryset.query.annotations:
            return queryset
        return queryset.annotate(**{alias: latest})

    def filter_queryset(self, queryset):
        """
        Restricts to the current models (see current_models), applies the filters that hold for
        every model, then restricts to the model types searched.
        """
        # Only the models of each event's latest completed modeling, as of the cutfile's moment
        queryset = current_models(queryset, self.cutoff)

        selected = [mt.slug for mt in self.selected_model_types]
        by_type = {slug: [] for slug in selected}
        for name, value in self.form.cleaned_data.items():
            if name == 'model_type':
                continue
            filter_ = self.filters[name]
            group = getattr(filter_, 'cutfile_group', None)
            if group not in CUTFILE_MODEL_TYPES_BY_SLUG:
                queryset = self.with_latest_diagnostic(queryset, filter_, value)
                queryset = filter_.filter(queryset, value)
            elif group in by_type:
                by_type[group].append((filter_, value))

        # If the user selects a model type but sets no thresholds, then
        # all models of that type should be included in the queryset.
        plain, filtered = [], Q()
        for slug in selected:
            model_type = CUTFILE_MODEL_TYPES_BY_SLUG[slug]
            if not by_type[slug]:
                plain.append(model_type.db_value)
                continue
            models = queryset.model._default_manager.filter(model_type=model_type.db_value)
            for filter_, value in by_type[slug]:
                models = filter_.filter(models, value)
            filtered |= Q(pk__in=models.values('pk'))
        return queryset.filter(Q(model_type__in=plain) | filtered)

    def _fields(self, group, params):
        """The bound form fields for a list of parameters, as the form template renders them."""
        form = self.form
        fields = []
        for param in params:
            base = f'{group}_{param.name}'
            if param.kind in ('text', 'choice'):
                bound = [form[base]]
                fields.append({'label': param.label, 'kind': 'single', 'field': bound[0]})
            else:
                bound = [form[base + '_min'], form[base + '_max']]
                fields.append({'label': param.label, 'kind': 'range', 'min': bound[0], 'max': bound[1]})
            fields[-1]['active'] = any(b.value() not in (None, '') for b in bound)
        return fields

    def layout(self):
        """
        The layout for the cutfile query form.
        The different sets of parameters are sectioned out into collapsible sets of
        fields to make a cleaner UI.
        """
        form = self.form
        selected = self.selected_model_types

        def leading(label, name):
            bound = form[name]
            return {'label': label, 'kind': 'single', 'field': bound,
                    'active': bound.value() not in (None, '')}

        source = {
            'id': 'source', 'title': 'Source parameters',
            'fields': [leading('Target name', 'query'), leading('Target', 'target')]
                      + self._fields('source', CUTFILE_SOURCE_PARAMS),
        }
        event = {'id': 'event', 'title': 'Event parameters',
                 'fields': self._fields('event', CUTFILE_EVENT_PARAMS)}
        model = {
            'id': 'model', 'title': 'Event model parameters',
            'model_types': [
                {'slug': mt.slug, 'label': mt.label, 'included': mt in selected,
                 'fields': self._fields(mt.slug, mt.params)}
                for mt in CUTFILE_MODEL_TYPES
            ],
            'common_fields': self._fields('model', CUTFILE_MODEL_PARAMS),
        }

        for section in (source, event):
            section['count'] = sum(f['active'] for f in section['fields'])
        model['count'] = (
            sum(f['active'] for f in model['common_fields'])
            + sum(f['active'] for mt in model['model_types'] if mt['included'] for f in mt['fields'])
        )
        sections = [source, event, model]
        for section in sections:
            section['open'] = section['count'] > 0
        if not any(section['open'] for section in sections):
            model['open'] = True

        return {'sections': sections, 'as_of_field': form['as_of'], 'selected_model_types': selected}

    class Meta:
        model = EventModel
        fields = []

CutfileFilterSet = type(_CutfileFilterSetBase)(
    'CutfileFilterSet', (_CutfileFilterSetBase,), _build_cutfile_filters()
)
