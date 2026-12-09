"""Shared pieces of the map dataset loaders (``load_hdx_data``, ``build_gridded_layer``, ``load_gridded_layers``)."""

from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

# Gridded layers are committed here as built: a spec (<name>.json) and its cells (<name>.geojson.gz)
GRIDDED_LAYERS_DIR = Path(__file__).resolve().parent / "data" / "gridded_layers"
BUNDLE_SUFFIX = ".geojson.gz"

STORAGE_PREFIX = "datasets"


def save_dataset_file(name: str, content: bytes) -> str:
    """Store a dataset file at a stable path, replacing any previous version, and return the stored name."""
    path = f"{STORAGE_PREFIX}/{name}"
    if default_storage.exists(path):
        default_storage.delete(path)
    return default_storage.save(path, ContentFile(content))


def bundle_path_for(spec_path: Path) -> Path:
    """Where ``build_gridded_layer`` writes the cells of a spec: next to it, same name."""
    return spec_path.with_name(f"{spec_path.stem}{BUNDLE_SUFFIX}")


def grid_file_name(key: str, shape: str, size_km: float) -> str:
    return f"{key}/{shape}-{size_km:g}km.geojson"
