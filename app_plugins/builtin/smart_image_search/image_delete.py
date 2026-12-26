"""Delete selected images from an explicitly configured image library."""
from model.InventoryManager import MATERIAL_IMAGE_SUFFIXES
from model.MediaLibraryDeletion import delete_library_files
from model.image_retrieval.index import DELETED_IMAGES_FOLDER


def trash_selected(paths, roots, progress, cancelled, *, permanent=False):
    return delete_library_files(paths, roots, progress, cancelled, permanent=permanent,
                                suffixes=MATERIAL_IMAGE_SUFFIXES,
                                retained_folder=DELETED_IMAGES_FOLDER, media_label="图片")
