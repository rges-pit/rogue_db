"""Constants of the training data the pipeline needs."""
DT = 0.008431805555555555  # days per slot (12.1418 min, the RMDC26 F146 cadence)
FLUX_SCALE = 0.01  # model input flux = asinh((flux / median - 1) / FLUX_SCALE)
BUCKET = 512  # batches are padded with unobserved slots to a multiple of this
