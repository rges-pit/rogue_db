import re
from tom_dataproducts.models import PhotometryReducedDatum, ReducedDatum
import numpy as np
import pandas as pd
import logging
from custom_code.models import (PSPLModel, FSPLModel, StraightLineModel, EventModel,
                                DavenportFlareModel, PitkinFlareModel,
                                EventDiagnostics)
from tom_targets.models import Target
from custom_code import utils
from django.core.files.base import ContentFile
import io
from datetime import datetime, UTC
from astropy.time import Time
import json
import corner
import warnings
from erfa import ErfaWarning
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap

logger = logging.getLogger(__name__)

def get_full_lightcurve(target, bandpass=None):
    """
    Function to retrieve the full timeseries PhotometryReducedDatums for a Target,
    selecting a specific bandpass if desired
    """

    if bandpass:
        photometry_qs = PhotometryReducedDatum.objects.filter(
            target__name=target.name, source_name=bandpass
        ).order_by("timestamp")
    else:
        photometry_qs = PhotometryReducedDatum.objects.filter(
            target__name=target.name
        ).order_by("timestamp")
    datasets = {}

    # Catch warnings caused by timestamps >5yrs away from latest leap second
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=ErfaWarning, message=".*dubious year.*")

        for rd in photometry_qs:
            ts = Time(rd.timestamp).jd
            passband = bandpass if bandpass else rd.bandpass
            if passband in datasets.keys():
                lc = datasets[passband]
            else:
                lc = []

            # Append the datapoint to the corresponding dataset
            try:
                lc.append([ts, rd.brightness, rd.brightness_error])
            except:
                # Necessary to handle the datapoints where only a limit is available.
                # Skipping these for now
                try:
                    lc.append([ts, rd.brightness, 1.0])
                except KeyError:
                    pass
            datasets[passband] = lc

    # Convert the accumulated lightcurves into numpy arrays:
    for passband, lc in datasets.items():
        datasets[passband] = np.array(lc)

    logger.info('Found ' + str(len(datasets)) + ' datasets')

    return datasets

def get_reduced_data(event, source_name=None):
    """Function to extract the timeseries data from a QuerySet of PhotometryReducedDatums, and
    creates the necessary arrays.
    Also accepts a QuerySet of generic ReducedDatums (lc_model, tabular, etc.) for the same
    target, used to identify pre-existing derived datasets.
    Note that the querysets must be provided separately and not derived directly from a query
    """

    if source_name:
        photometry_qs = PhotometryReducedDatum.objects.filter(
            target__name=event.target.name, source_name=source_name
        ).order_by("timestamp")
    else:
        photometry_qs = PhotometryReducedDatum.objects.filter(
            target__name=event.target.name
        ).order_by("timestamp")
    datasets = {}

    # Catch warnings caused by timestamps >5yrs away from latest leap second
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=ErfaWarning, message=".*dubious year.*")

        # Select only those datapoints from the lightcurves that lie within the event window
        for rd in photometry_qs:
            ts = Time(rd.timestamp).jd
            if ts >= event.start_time and ts <= event.start_time + event.duration:
                # Identify different lightcurves from the filter label given
                passband = rd.bandpass
                if passband in datasets.keys():
                    lc = datasets[passband]
                else:
                    lc = []

                # Append the datapoint to the corresponding dataset
                try:
                    lc.append([ts, rd.brightness, rd.brightness_error])
                except:
                    # Necessary to handle the datapoints where only a limit is available.
                    # Skipping these for now
                    try:
                        lc.append([ts, rd.brightness, 1.0])
                    except KeyError:
                        pass

                datasets[passband] = lc

    # Convert the accumulated lightcurves into numpy arrays:
    for passband, lc in datasets.items():
        datasets[passband] = np.array(lc)

    logger.info('Found ' + str(len(datasets)) + ' datasets')

    return datasets

def get_baseline_data(event, source_name=None):
    """
    Function to retrieve the full lightcurve of the source, removing those sections of it
    which are flagged as events

    Parameters:
        event  Event object
        bandpass str [optional] Filter of lightcurve to select

    Returns:
        datasets dict   Dictionary of lightcurve arrays
    """

    # Extract the lightcurve segment for this event
    datasets = get_reduced_data(event, source_name=source_name)

    # Filter the lightcurves to select points at the baseline.
    # Since the event lightcurve segment has already been cropped to include
    # only data within the event window, we assume the baseline points are most numerous
    # and select those points within +/-1 sigma of the median
    filtered_datasets = {}
    sigma = 3.0
    for passband, lightcurve in datasets.items():
        median_mag = np.median(lightcurve[:,1])
        stddev = np.median(lightcurve[:,2])*2
        idx1 = np.where(lightcurve[:,1] <= median_mag + sigma*stddev)[0]
        idx2 = np.where(lightcurve[:,1] >= median_mag - sigma*stddev)[0]
        idx = list(set(idx1).intersection(set(idx2)))
        filtered_datasets[passband] = lightcurve[idx,:]

    logger.info('Found ' + str(len(filtered_datasets)) + ' filtered datasets')

    return filtered_datasets


def fetch_lightcurve(datasets):
    """
    Function to extract the prioritized single lightcurve from a set of multiple datasets.
    This is used when a fitting function is designed to handle a single lightcurve,
    and the lightcurves are not normalized.
    """

    # If a dataset_id is given, extract the lightcurve data as an array.
    # If not, extract the first lightcurve found from the following
    # passbands in order of priority
    lightcurve = np.zeros(1)
    priority_order = [
        'Roman_F146', 'Roman_F184', 'Roman_F213',
        'F146', 'F184', 'F213',
        'I', 'OGLE-I', 'ip', 'G',
        'i_ZTF', 'r_ZTF', 'R', 'g_ZTF', 'gp'
    ]

    dataset_order = [passband for passband in priority_order if passband in datasets.keys()]

    if len(dataset_order) > 0:
        lightcurve = extract_photometry_from_dataset(datasets, dataset_order[0])

    return lightcurve

def extract_photometry_from_dataset(datasets, dataset_id, emag_limit=None):
    """
    Function to extract the photometry from a single dataset

    Returns:
        lightcurve  array with columns 'time', 'mag', 'err_mag'
    """

    photometry = datasets[dataset_id]

    # Enabling optional filtering for datapoints of low photometric precision
    if emag_limit:
        mask = (np.abs(photometry[:, -2].astype(float)) < emag_limit)
    else:
        mask = (np.abs(photometry[:, -2].astype(float)) < 99.0)

    return photometry[mask].astype(float)

def get_model_types_list():
    return {
        'pspl': 'PSPL microlensing',
        'fspl': 'FSPL microlensing',
        'davenport_flare': 'Davenport flare',
        'pitkin_flare': 'Pitkin flare',
        'straight_line': 'Straight line',
        'baseline': 'Baseline'
    }

def store_pylima_model_lightcurves(event, pyLIMA_results):
    """Function to store in the TOM the timeseries lightcurves corresponding to fitted
    PSPL and FSPL models.
    The input is a model fit object from PyLIMA.

    Note that this function has to be separate from the MicrolensingTarget class because it uses the
    ReducedDatum objects.  Circular imports result if you try to import ReducedDatums from the Target object
    """

    model_time = datetime.now(UTC)

    # Map array -> database keywords
    model_types_list = get_model_types_list()

    for model_type in ['pspl', 'fspl']:
        if 'model_telescope_' + model_type in pyLIMA_results.keys():

            # Extract the model lightcurve timeseries from the PyLIMA fit object
            model_tel = pyLIMA_results['model_telescope_' + model_type]
            if model_tel and len(model_tel.lightcurve) > 0:
                data = {
                    'lc_model_time': model_tel.lightcurve['time'].value.tolist(),
                    'lc_model_magnitude': model_tel.lightcurve['mag'].value.tolist()
                }

                # If there is no existing model for this target, create one
                data_type = 'lc_model_' + str(event.event_id) + '_' + model_types_list[model_type]
                qs = ReducedDatum.objects.filter(target=event.target, data_type=data_type)
                if qs.count() == 0:
                    rd = ReducedDatum.objects.create(
                        timestamp=model_time,
                        value=data,
                        source_name='RogueDB',
                        source_location=event.target.name,
                        data_type=data_type,
                        target=event.target
                    )
                    logger.info('Created ' + model_type + ' lightcurve model datum for ' + event.target.name)

                # If there is a pre-existing model, update it
                else:
                    rd = qs[0]
                    rd.timestamp = model_time
                    rd.value = data
                    rd.source_name = 'RogueDB'
                    rd.source_location = event.target.name
                    rd.data_type = data_type
                    rd.target = event.target
                    rd.save()
                    logger.info('Updated existing ' + model_type + ' lightcurve model datum for ' + event.target.name)

            else:
                logger.info('No model ' + model_type + ' lightcurve to store for ' + event.target.name)

    return event

def store_model_lightcurve(event, results, model_type):
    """
    Function to store a generic model lightcurve as a ReducedDatum

    Parameters:
        event   Event
        results dict    Must have item 'model_lc': np.array with columns time, mag
        model_type  str  key word to select the correct model type
    """

    model_time = datetime.now(UTC)

    # Map array -> database keywords
    model_types_list = get_model_types_list()

    if 'model_lc' in results.keys():
        data = {
            'lc_model_time': results['model_lc'][:,0].tolist(),
            'lc_model_magnitude': results['model_lc'][:,1].tolist()
        }

        # If there is no existing model for this target, create one
        data_type = 'lc_model_' + str(event.event_id) + '_' + model_types_list[model_type]
        qs = ReducedDatum.objects.filter(target=event.target, data_type=data_type)

        if qs.count() == 0:
            rd = ReducedDatum.objects.create(
                timestamp=model_time,
                value=data,
                source_name='RogueDB',
                source_location=event.target.name,
                data_type=data_type,
                target=event.target
            )
            logger.info('Created ' + model_type + ' lightcurve model datum for ' + event.target.name)

        # If there is a pre-existing datum, update it
        else:
            rd = qs[0]
            rd.timestamp = model_time
            rd.value = data
            rd.source_name = 'RogueDB'
            rd.source_location = event.target.name
            rd.data_type = data_type
            rd.target = event.target
            rd.save()
            logger.info('Updated existing ' + model_type + ' lightcurve model datum for ' + event.target.name)

def generate_periodogram(source, power, frequency):
    """
    Function to draw the periodogram for a source, and keep the picture with the source. The picture
    of an earlier calculation is replaced.
    """

    fig, ax = plt.subplots(1, 1, figsize=(6,5))
    ax.plot(frequency, power, 'k-', linewidth=0.5)

    # The frequencies run over decades, a fine grid of them over half a million, and what there
    # is to see is at the low frequencies, the long periods, at the left
    [ymin, ymax] = ax.get_ylim()
    ymin = max(0.0, ymin)
    ax.set_ylim([ymin, ymax])
    ax.set_xscale('log')
    ax.tick_params(axis='x', which='both', labelrotation=45)
    ax.set_xlabel('Frequency [1/day]')
    ax.set_ylabel('Power')

    # bbox_inches='tight': the tick labels of the y axis and the x label are otherwise cut off
    buf = io.BytesIO()
    fig.savefig(buf, format='png', bbox_inches='tight')
    plt.close(fig)

    file_name = source.name + '_periodogram.png'
    utils.replace_image_file(source.periodogram, file_name, ContentFile(buf.getvalue()))
    Target.objects.filter(pk=source.pk).update(periodogram=source.periodogram.name)

    logger.info('Created periodogram plot for ' + source.name)

def store_microlensing_model_parameters(event, process, pylima_results):
    """Function to store the fitted model parameters in the TOM"""

    if 'best_model' in pylima_results.keys():
        # Fetch existing PSPL and FSPL models for this event, or create them,
        # and update them with the fitted parameters
        pspl_model = create_microlensing_model(event, process, pylima_results, 'pspl')
        fspl_model = create_microlensing_model(event, process, pylima_results, 'fspl')

        logger.info('Stored model parameters for event ' + event.target.name)
        return pspl_model, fspl_model

    else:
        logger.error('No best fit model results from pyLIMA; no model stored')
        return None, None

def create_microlensing_model(event, process, fit_results, model_type):
    """
    Update the provided microlensing Model object, which may be of any type, with
    the dictionary of fitted results.  Note that the type of the Model and results must match.
    If an unknown type of model is requested, mulens_model = None and no action will be taken.
    """

    if len(fit_results[model_type]) > 0:
        model_types_list = get_model_types_list()
        db_model_type = model_types_list[model_type]
        if db_model_type == 'PSPL microlensing':
            mulens_model = PSPLModel.objects.create(
                event=event,
                process=process,
                model_type='PSPL microlensing'
            )
        elif db_model_type == 'FSPL microlensing':
            mulens_model = FSPLModel.objects.create(
                event=event,
                process=process,
                model_type='FSPL microlensing'
            )
        if mulens_model and len(fit_results[model_type]) > 0:
            mulens_model.t0 = fit_results[model_type]['t0']
            mulens_model.t0_error = fit_results[model_type]['t0_error']
            mulens_model.u0 = fit_results[model_type]['u0']
            mulens_model.u0_error = fit_results[model_type]['u0_error']
            mulens_model.tE = fit_results[model_type]['tE']
            mulens_model.tE_error = fit_results[model_type]['tE_error']
            mulens_model.piEN = fit_results[model_type]['piEN']
            mulens_model.piEN_error = fit_results[model_type]['piEN_error']
            mulens_model.piEE = fit_results[model_type]['piEE']
            mulens_model.piEE_error = fit_results[model_type]['piEE_error']
            if mulens_model.model_type == 'FSPL microlensing':
                mulens_model.rho = fit_results[model_type]['rho']
                mulens_model.rho_error = fit_results[model_type]['rho_error']
            mulens_model.chisq = fit_results[model_type]['chi2']
            mulens_model.red_chisq = fit_results[model_type]['red_chi2']
            mulens_model.BIC = fit_results[model_type]['BIC']
            mulens_model.A = fit_results[model_type]['A0']
            mulens_model.A_error = fit_results[model_type]['A0_error']
            mulens_model.blend_parameters = {
                'source_magnitude': fit_results[model_type]['source_magnitude'],
                'source_mag_error': fit_results[model_type]['source_mag_error'],
                'blend_magnitude': fit_results[model_type]['blend_magnitude'],
                'blend_mag_error': fit_results[model_type]['blend_mag_error']
            }
            mulens_model.fit_method = fit_results[model_type]['fit_method']
            if fit_results[model_type]['fit_method'] == 'MCMC':
                mulens_model.tau = fit_results[model_type]['tau']
                mulens_model.tau_threshold = fit_results[model_type]['tau_threshold']
            mulens_model.save()

            logger.info('Stored ' + mulens_model.model_type
                        + ' model parameters for event ' + mulens_model.event.target.name)

        return mulens_model

    else:
        return None

def store_straightline_model_parameters(event, process, results, model_type):
    """
    Store the model parameters for a straight-line model.
    Always creates a new model entry for reproducibiliy of cutfile results
    """

    if len(results['coeffs']) > 0:
        slmodel = StraightLineModel.objects.create(
            event = event,
            process = process,
            model_type = model_type,
            chisq = results['chisq'],
            red_chisq = results['red_chisq'],
            BIC = results['BIC'],
            fit_covariance = json.dumps(results['covar'].tolist()),
            intercept = results['coeffs'][1],
            gradient = results['coeffs'][0],
            fit_method = results['fit_method']
        )

        logger.info('Stored straight line model parameters and diagnostics for event ' + event.target.name)

        return slmodel

    else:
        return None

def store_davenportflare_model_parameters(event, process, results):
    """
    Function to store the parameters from a Davenport flare model fit

    This function stores the first entry in the list of fitted flares
    """

    if len(results) > 0:
        flare = DavenportFlareModel.objects.create(
            event=event,
            process=process,
            model_type='Davenport flare',
            t_peak=results['t_peak'],
            t_peak_error=results['t_peak_error'],
            peak_amplitude=results['peak_amplitude'],
            peak_amplitude_error=results['peak_amplitude_error'],
            t_FWHM=results['t_FWHM'],
            t_FWHM_error=results['t_FWHM_error'],
            red_chisq=results['red_chisq'],
            chisq=results['chisq'],
            BIC=results['BIC'],
            fit_method=results['fit_method'],
            tau=results['tau'],
            tau_threshold=results['tau_threshold']
        )

        logger.info('Stored Davenport flare model parameters for event ' + event.target.name)

    else:
        flare = None

    return flare

def store_pitkinflare_model_parameters(event, process, results):
    """
    Function to store the parameters from a Pitkin flare model fit

    This function stores the first entry in the list of fitted flares
    """

    if len(results) > 0:

        flare = PitkinFlareModel.objects.create(
            event=event,
            process=process,
            model_type='Pitkin flare',
            t_peak=results['t_peak'],
            t_peak_error=results['t_peak_error'],
            peak_amplitude=results['peak_amplitude'],
            peak_amplitude_error=results['peak_amplitude_error'],
            tau_gaussian_rise=results['tau_gaussian_rise'],
            tau_gaussian_rise_error=results['tau_gaussian_rise_error'],
            tau_exponential_decay=results['tau_exponential_decay'],
            tau_exponential_decay_error=results['tau_exponential_decay_error'],
            chisq=results['chisq'],
            red_chisq=results['red_chisq'],
            BIC=results['BIC'],
            fit_method=results['fit_method'],
            tau=results['tau'],
            tau_threshold=results['tau_threshold']
        )

        logger.info('Stored Pitkin flare model parameters for event ' + event.target.name)

    else:
        flare = None

    return flare

def generate_corner_plot(emodel, results, file_name):
    """
    Function to create a corner plot of MCMC samples.

    If the MCMC fit failed to converge, it returns a results dictionary
    with no 'samples' entry. In that case no plot is generated, and any
    corner plot already stored against this EventModel from an earlier,
    successful fit is removed.

    Parameters:
        emodel  EventModel object
        results Dict    Results of model fitting
        file_name str   Filename for corner plot
    """

    if 'samples' in results.keys():
        fig = corner.corner(
            results['samples'][:, results['sample_columns']], labels=results['parameter_labels']
        )

        buf = io.BytesIO()
        fig.savefig(buf, format='png')
        plt.close(fig)

        utils.replace_image_file(emodel.corner_plot, file_name, ContentFile(buf.getvalue()))
        EventModel.objects.filter(pk=emodel.pk).update(corner_plot=emodel.corner_plot.name)

        # Output npy of MCMC chains
        # Named as the plot is, with _corner_plot taken out: X_PSPL_corner_plot_12.png has the chains
        # X_PSPL_12_mcmc_chains.npy (12 being the modeling process)
        stem = re.sub(r'_corner_plot(_\d+)?$', r'\1', file_name.removesuffix('.png'))
        mcmcfile = stem + '_mcmc_chains.npy'
        utils.store_array_as_np(results['samples'], mcmcfile, emodel.mcmc_chains)

        EventModel.objects.filter(pk=emodel.pk).update(
            mcmc_chains=emodel.mcmc_chains
        )

    elif emodel and (emodel.corner_plot or emodel.mcmc_chains):
        emodel.corner_plot.delete(save=False)
        emodel.mcmc_chains.delete(save=False)
        EventModel.objects.filter(pk=emodel.pk).update(corner_plot=None, mcmc_chains=None)

def estimate_peak_mag(lcevent):
    """
    Function to estimate an event's peak magnitude if none is given in the alert packet
    """
    datasets = get_reduced_data(lcevent, source_name='Roman_F146')
    lightcurve = fetch_lightcurve(datasets)

    idx = np.where(
        (lightcurve[:,0] >= lcevent.start_time)
        & (lightcurve[:,0] <= lcevent.start_time + lcevent.duration))[0]

    if len(idx) > 0:
        return lightcurve[idx,1].min()
    else:
        return None

def plot_encroman_umap(source, pipe, results, PRIOR_FFP, background=False):
    """
    Function to plot the UMAP inference parameter space generated by EncRoman
    Based on a notebook by Phil van Lane
    """

    # Load the model's library of 24,000 validation light curves, and index the
    # different categories
    ref = pd.DataFrame(pipe.umap_reference)

    ref["group"] = np.where(ref.cls == "ffp", "FFP",
                            np.where(ref.n_catalogued >= 2, "flares (2+ catalogued)", "flare (1 catalogued)"))

    # Set plot limits
    pad_x, pad_y = 0.04 * np.ptp(ref.umap_x), 0.04 * np.ptp(ref.umap_y)
    XLIM, YLIM = (ref.umap_x.min() - pad_x, ref.umap_x.max() + pad_x), (
    ref.umap_y.min() - pad_y, ref.umap_y.max() + pad_y)

    # Set plot colors
    COL = {"FFP": "#f47230", "flare (1 catalogued)": "#257de0", "flares (2+ catalogued)": "#00b894"}
    cmap = LinearSegmentedColormap.from_list("flare_to_ffp", [COL["flare (1 catalogued)"], "#bdbcb8", COL["FFP"]])

    INK, INK2, RULE, BG = "#0b0b0b", "#52514e", "#d9d8d4", "#efeeeb"  # BG: reference points behind other points
    plt.rcParams.update({"axes.edgecolor": RULE, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
                         "axes.titlecolor": INK, "axes.spines.top": False, "axes.spines.right": False, "font.size": 11})

    fig, ax = plt.subplots(figsize=(9, 7.5))
    ax.set(xlim=XLIM, ylim=YLIM, xlabel="umap_x", ylabel="umap_y")

    # Plot the UMAP space for the reference library in gray if 'background' otherwise color-code by category
    if background:
        ax.scatter(ref.umap_x, ref.umap_y, s=2, color=BG, lw=0)

    else:
        for g in COL:
            m = ref.group == g
            ax.scatter(ref.umap_x[m], ref.umap_y[m], s=2, color=COL[g], alpha=0.2, lw=0, label=f"{g} ({m.sum():,})")

    # Plot the source's UMAP coordinates
    for nf, marker, label in ((False, "o", "event found"), (True, "s", "nothing_found")):
        m = results.nothing_found == nf
        ax.plot([results.umap_x[m], results.umap_x[m]], YLIM, c='grey', alpha=0.2, ls='--')
        ax.plot(XLIM, [results.umap_y[m], results.umap_y[m]], c='grey', alpha=0.2, ls='--')
        sc = ax.scatter(results.umap_x[m], results.umap_y[m], c=results.p_ffp_vs_flare_at_prior[m], cmap=cmap, vmin=0, vmax=1, s=60,
                        marker=marker, edgecolor=INK2 if nf else "white", lw=0.6, label=f"{label} ({m.sum()})")
    fig.colorbar(sc, ax=ax, fraction=0.04, pad=0.02, label=f"p_ffp_vs_flare at PRIOR_FFP = {PRIOR_FFP}")

    leg = ax.legend(frameon=False, markerscale=1, fontsize=10, loc="best")
    for h in leg.legend_handles:
        h.set_alpha(1)

    buf = io.BytesIO()
    fig.savefig(buf, format='png', bbox_inches='tight')
    plt.close(fig)

    file_name = source.name + '_encroman_umap.png'
    utils.replace_image_file(source.encroman_umap, file_name, ContentFile(buf.getvalue()))
    Target.objects.filter(pk=source.pk).update(encroman_umap=source.encroman_umap.name)

    logger.info('Created EncRoman UMAP plot for ' + source.name)