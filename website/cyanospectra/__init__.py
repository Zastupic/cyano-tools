"""cyanospectra - analysis and deconvolution of in vivo absorption spectra of cyanobacteria.

Vendored into CyanoTools from github.com/teridan28/AI-agents (cyanospectra 0.1.0, T. Danisova).
Not copied: agent.py (sends raw spectra to an LLM) and classification.py (sklearn models; out of
scope). See UPSTREAM.md for every change against the original.
"""
from .parsing import (parse_table, parse_pasted, parse_metadata, metadata_from_names, parse_excel_bytes,
                      merge_spectra)
from .qc import run_qc, has_errors
from .preprocessing import (preprocess, correct_scattering, smooth, normalise, average_replicates,
                            derivative, difference)
from .reference import ReferenceLibrary, default_library, get_library, LIBRARIES
from .deconvolution import deconvolve, get_deconvolver, GaussianDeconvolver, NNLSDeconvolver
from .derived import pigment_ratios
from .synthetic import generate_spectrum, generate_dataset
from .benchmark import run_benchmark, run_condition
from .interpretation import interpret_ratios
from .pipeline import analyze, export_excel, to_json, from_json, method_disagreement
from ._utils import group_of, suggest_group_mode
from . import extracts, viz, pigments, algae, examples, package, uncertainty

__version__ = "0.1.0+cyanotools.1"
__all__ = [n for n in dir() if not n.startswith("_")]
