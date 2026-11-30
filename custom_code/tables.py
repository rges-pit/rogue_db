import django_tables2 as tables

from django.db.models import F
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from tom_common.htmx_table import HTMXTable
from .models import RGESAlert, EventModel, Event
from tom_targets.models import Target


class RGESAlertTable(HTMXTable):

    target = tables.Column(
        linkify=True,
        attrs={"a": {"hx-boost": "false"}}
    )
    alert_neural_network_confidence = tables.Column(verbose_name='Confidence (%)')

    class Meta(HTMXTable.Meta):
        model = RGESAlert
        fields = [
            'roman_id', 'target', 'alert_classification',
            'alert_neural_network_confidence', 'alert_delta_chi2', 'alert_timestamp',
            'alert_origin', 'ffp_candidate',
        ]
        # HTMXTable declares a 'selection' checkbox column for bulk actions; alerts
        # have no such grouping form, so it's excluded here.
        exclude = ['selection']

    partial_template_name = "custom_code/partials/alert_table_partial.html"


class EventModelTable(HTMXTable):
    """
    Lists EventModel rows including all model types.
    """

    # EventModel has no direct target field
    target = tables.Column(
        accessor='event__target',
        order_by='event__target',
        linkify=True,
        attrs={"a": {"hx-boost": "false"}}
    )

    class Meta(HTMXTable.Meta):
        model = EventModel
        fields = [
            'target', 'model_type', 'chisq', 'BIC'
        ]

        exclude = ['selection']

    partial_template_name = "custom_code/partials/eventmodel_table.html"

    def render_model_type(self, value, record):
        if not value:
            return value
        url = f"{reverse('eventmodels:parameters')}?model={record.pk}"
        return format_html(
            '<a href="#" hx-get="{}" hx-target="#model-parameters-container" '
            'hx-swap="innerHTML" hx-indicator="#model-parameters-progress">{}</a>',
            url, value,
        )

class EventRenderMixin:
    """
    Shared render_* methods for Event-based tables (EventTable, TargetEventTable).

    Deliberately NOT a Table subclass, and EventTable/TargetEventTable
    deliberately don't subclass each other -- django-tables2's
    DeclarativeColumnsMetaclass starts a subclass's base_columns as a full
    copy of the parent's base_columns, and Meta.fields on the subclass only
    ever adds/overrides columns, never removes them (only Meta.exclude does).
    So a smaller Meta.fields list on a Table subclass silently fails to
    narrow down an inherited column set -- confirmed by reading the
    metaclass source after TargetEventTable(EventTable) started leaking
    every column EventTable gained after it was first written. Two
    independent HTMXTable subclasses sharing this mixin avoids that trap
    entirely, regardless of how either Meta.fields list grows later.
    """

    def render_event_id(self, value, record):
        if not value:
            return value
        url = f"{reverse('eventmodels:list')}?event={record.pk}"
        return format_html(
            '<a href="#" hx-get="{}" hx-target="#event-models-container" '
            'hx-swap="innerHTML" hx-indicator="#event-models-progress">{}</a>',
            url, value,
        )

    def render_thumbnail(self, value):
        # value is the ImageFieldFile -- falsy when no file is set (older
        # Events predating this feature, or generation still pending/failed).
        # .url goes through the storage backend, so this works unchanged
        # whether files live on local disk or (later) S3.
        if not value:
            return ''
        return format_html('<img src="{}" alt="lightcurve thumbnail" style="max-height: 60px;">', value.url)


# The diagnostics of an event that its table shows: from its latest modeling, which the view adds to
# each event as attributes of these names (see EventListView)
EVENT_TABLE_DIAGNOSTICS = [
    'delta_chi2_PSPL', 'delta_BIC_PSPL', 'delta_chi2_FSPL', 'delta_BIC_FSPL',
    'delta_chi2_PSPL_bestflare', 'delta_BIC_PSPL_bestflare',
    'delta_chi2_FSPL_bestflare', 'delta_BIC_FSPL_bestflare',
    'DIA_centroid_shift', 'PSF_centroid_shift', 'nearest_moving_object',
]


class EventTable(EventRenderMixin, HTMXTable):
    """
    Table to present information on lightcurve events, across every target.
    """

    target = tables.Column(linkify=True, attrs={"a": {"hx-boost": "false"}})

    # Declared, not left to be made from the model's ImageField: that makes a FileColumn, which links
    # what it shows to the file, and the table's hx-boost then loads the picture's bytes into the table
    thumbnail = tables.Column(orderable=False)

    # The event's diagnostics are not fields of the Event, but annotations the view adds
    delta_chi2_PSPL = tables.Column(verbose_name='Δχ² PSPL')
    delta_BIC_PSPL = tables.Column(verbose_name='ΔBIC PSPL')
    delta_chi2_FSPL = tables.Column(verbose_name='Δχ² FSPL')
    delta_BIC_FSPL = tables.Column(verbose_name='ΔBIC FSPL')
    delta_chi2_PSPL_bestflare = tables.Column(verbose_name='Δχ² PSPL best flare')
    delta_BIC_PSPL_bestflare = tables.Column(verbose_name='ΔBIC PSPL best flare')
    delta_chi2_FSPL_bestflare = tables.Column(verbose_name='Δχ² FSPL best flare')
    delta_BIC_FSPL_bestflare = tables.Column(verbose_name='ΔBIC FSPL best flare')
    DIA_centroid_shift = tables.Column(verbose_name='DIA centroid shift')
    PSF_centroid_shift = tables.Column(verbose_name='PSF centroid shift')
    nearest_moving_object = tables.Column(verbose_name='Nearest moving object')

    class Meta(HTMXTable.Meta):
        model = Event
        # Scrolls horizontally: this table has more columns than fit across the page
        template_name = 'custom_code/event_table_scroll.html'
        fields = [
            'target', 'thumbnail', 'event_id', 'start_time', 'duration',
            *EVENT_TABLE_DIAGNOSTICS, 'period'
        ]
        # HTMXTable declares a 'selection' checkbox column for bulk actions; alerts
        # have no such grouping form, so it's excluded here.
        exclude = ['selection']

    partial_template_name = "custom_code/partials/event_table.html"

    def render_event_id(self, value, record):
        # Overrides EventRenderMixin.render_event_id: on the standalone Events
        # page, event_id -> EventDetailView
        if not value:
            return value
        url = reverse('events:detail', kwargs={'pk': record.pk})

        # It's necessary to set hx-boost="false" here to avoid clicks on the
        # event_id link being intercepted by AJAX and interpreted as a responsive table
        return format_html('<a href="{}" hx-boost="false">{}</a>', url, value)


class TargetEventTable(EventRenderMixin, HTMXTable):
    """
    Events table for the Events associated with a specific Target -- omits
    the target column EventTable has, since every row is already known to
    belong to the target whose page you're on.
    """

    # Not a model field -- empty_values=() makes django-tables2 always call
    # render_event_detail rather than treating a missing attribute as empty.
    event_detail = tables.Column(empty_values=(), verbose_name='', orderable=False)

    class Meta(HTMXTable.Meta):
        model = Event
        fields = [
            'event_id', 'event_detail', 'start_time', 'duration'
        ]
        exclude = ['selection']

    partial_template_name = "custom_code/partials/event_table.html"

    def render_event_detail(self, record):
        # event_id (via EventRenderMixin.render_event_id) still HTMX-swaps the
        # EventModel table on this tab -- this is a separate, plain link to
        # the full EventDetailView page, same hx-boost="false" reasoning as
        # EventTable.render_event_id.
        url = reverse('events:detail', kwargs={'pk': record.pk})
        return format_html('<a href="{}" hx-boost="false">Details</a>', url)

class TargetTable(HTMXTable):

    # Override selection column with Target-specific form binding
    selection = tables.CheckBoxColumn(
        accessor="pk",
        orderable=False,
        attrs={
            "input": {
                "name": "selected-target",
                "form": "grouping-form"
            },
            "th__input": {
                "class": "header-checkbox",
                "form": "grouping-form",
                "onclick": "event.stopPropagation();"
            }
        }
    )

    name = tables.Column(
        linkify=True,
        attrs={"a": {"hx-boost": "false"}}
    )

    class Meta(HTMXTable.Meta):
        model = Target
        fields = ['selection', 'name', 'ra', 'dec']

    # Override to use Target-specific partial
    partial_template_name = "tom_targets/partials/target_table_partial.html"


class CutfileTable(EventRenderMixin, HTMXTable):
    """
    Results of a cutfile search: one row per Event that has a model the search selected, with its
    lightcurve thumbnail and its best-fit model (the one with the lowest chisq). A button opens the
    row out, so that the model, chisq and BIC cells list all of the event's current models, a line
    each and in the same order, in place of the best-fit's. The button is in the model cell, with the
    number of models. The view adds the best model's values (see
    filters.annotate_best_model) and the list (models_shown) to each event.

    Separate from EventModelTable (used by the Event Models page) because the columns differ.
    """

    target = tables.Column(
        order_by='target__name',
        verbose_name='Source name',
        linkify=True,
        attrs={"a": {"hx-boost": "false"}}
    )
    thumbnail = tables.Column(orderable=False)
    event_id = tables.Column(verbose_name='Event ID')
    duration = tables.Column(verbose_name='Duration [d]')
    # These render even when there's no best-fit model, for the list of models in its place
    best_model_type = tables.Column(verbose_name='Best-fit model', empty_values=())
    best_chisq = tables.Column(verbose_name='Chisq', empty_values=())
    best_BIC = tables.Column(verbose_name='BIC', empty_values=())

    class Meta(HTMXTable.Meta):
        model = Event
        fields = [
            'target', 'thumbnail', 'event_id', 'duration', 'best_model_type', 'best_chisq', 'best_BIC'
        ]
        exclude = ['selection']

    partial_template_name = "custom_code/partials/eventmodel_table.html"

    @staticmethod
    def toggle(models):
        """
        The button that opens the row out to list the event's models, and closes it (see the cutfile
        page's script), with how many there are. It's in the cell in both states, for the list has
        the one that's shown when the row is open.
        """
        if not models:
            return ''
        return format_html(
            ' <button type="button" class="btn btn-sm btn-outline-secondary py-0 px-2 ms-1 model-toggle" '
            'aria-expanded="false"><span class="model-chevron" aria-hidden="true"></span> {} model{}</button>',
            len(models), '' if len(models) == 1 else 's',
        )

    @staticmethod
    def cell(best, lines):
        """
        A cell that is the best-fit's value, or, when the row is open, the lines of all the models.
        Each of the lines is the same height, so that those of the three cells meet.
        """
        return format_html('<span class="best-only">{}</span><div class="all-models">{}</div>', best, lines)

    @staticmethod
    def model_lines(models, show):
        """A line of a cell for each model, shown by `show`; those that the search didn't select are muted"""
        return format_html_join(
            '', '<span class="model-line{}"{}>{}</span>',
            (('' if model['selected'] else ' text-secondary',
              '' if model['selected'] else mark_safe(' title="Not selected by the search"'),
              show(model)) for model in models),
        )

    def render_best_model_type(self, value, record):
        def link(model_pk, name):
            return format_html(
                '<a href="#" hx-get="{}" hx-target="#model-parameters-container" '
                'hx-swap="innerHTML" hx-indicator="#model-parameters-progress">{}</a>',
                parameters_url(model_pk), name,
            )

        models = getattr(record, 'models_shown', [])

        def show(model):
            # The first of the models is the best fit, if there is one: where the button is, as it is by the best fit
            best = mark_safe(' <span class="badge text-bg-success">best fit</span>') if model['best'] else ''
            return format_html('{}{}{}', link(model['pk'], model['model_type']), best,
                               self.toggle(models) if model is models[0] else '')

        best = format_html('{}{}', link(record.best_model_pk, value) if value else DASH, self.toggle(models))
        return self.cell(best, self.model_lines(models, show))

    def render_best_chisq(self, value, record):
        return self.cell(
            number(value), self.model_lines(getattr(record, 'models_shown', []), lambda model: number(model['chisq'])))

    def render_best_BIC(self, value, record):
        return self.cell(
            number(value), self.model_lines(getattr(record, 'models_shown', []), lambda model: number(model['BIC'])))

    def render_duration(self, value):
        return f'{value:.2f}'

    def render_event_id(self, value, record):
        if not value:
            return value
        url = reverse('events:detail', kwargs={'pk': record.pk})
        return format_html('<a href="{}" hx-boost="false">{}</a>', url, value)

    # An event with no best model (none of its models has a chisq) comes last, whichever way it is sorted
    def order_best_chisq(self, queryset, is_descending):
        return self.order_nulls_last(queryset, 'best_chisq', is_descending), True

    def order_best_BIC(self, queryset, is_descending):
        return self.order_nulls_last(queryset, 'best_BIC', is_descending), True

    @staticmethod
    def order_nulls_last(queryset, name, is_descending):
        ordering = F(name).desc(nulls_last=True) if is_descending else F(name).asc(nulls_last=True)
        return queryset.order_by(ordering, 'pk')


DASH = '\u2014'


def number(value):
    """A chisq or BIC as the table shows it: 2 decimal places, or a dash if there isn't one"""
    return DASH if value is None else f'{value:.2f}'


def parameters_url(model_pk):
    """Where the fit parameters of a model are got from, to show them on the page"""
    return f"{reverse('eventmodels:parameters')}?model={model_pk}"
