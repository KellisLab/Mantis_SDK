"""enum values must match the backend serializer keys and serialize as plain strings."""
import json

from mantis_sdk import AIProvider, DataType, ReducerModels, SpacePrivacy


def test_enums_serialize_as_strings():
    assert json.dumps({"r": ReducerModels.UMAP}) == '{"r": "UMAP"}'
    assert json.dumps({"p": SpacePrivacy.PRIVATE}) == '{"p": "private"}'
    assert json.dumps({"a": AIProvider.OpenAI}) == '{"a": "openai"}'


def test_custom_model_is_snake_case():
    # the old sdk used "customModel" which DRF silently dropped.
    assert DataType.CustomModel.value == "custom_model"


def test_datatype_all_matches_backend_serializer():
    # ALL_DATA_TYPES from synthesis/serializing/serializers.py + delete.
    expected = {
        "title", "semantic", "numeric", "categoric", "date", "links",
        "custom_model", "image", "geospatial", "coordinate1", "coordinate2",
        "connection", "vector", "delete",
    }
    assert {str(d) for d in DataType} == expected


def test_reducer_coerce_canonicalizes_loose_strings():
    # create() takes `reducer` as an enum member or a plain string; both land on the value.
    assert ReducerModels.coerce(ReducerModels.TSNE) == "t-SNE"
    assert ReducerModels.coerce("tsne") == "t-SNE"
    assert ReducerModels.coerce("t-sne") == "t-SNE"
    assert ReducerModels.coerce(" TSNE ") == "t-SNE"
    assert ReducerModels.coerce("umap") == "UMAP"
    # PCA is the PCA-then-UMAP pipeline, so its name resolves to "PCA+UMAP".
    assert ReducerModels.coerce("pca") == "PCA+UMAP"
    assert ReducerModels.coerce("PCA+UMAP") == "PCA+UMAP"


def test_reducer_coerce_passes_unknown_through():
    # a reducer the backend gains before the sdk does should still reach it verbatim.
    assert ReducerModels.coerce("pacmap") == "pacmap"
