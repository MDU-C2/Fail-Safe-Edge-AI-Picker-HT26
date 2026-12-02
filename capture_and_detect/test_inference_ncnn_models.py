"""Validate complete NCNN exports before any runtime or download is started."""

import hashlib
import json
import shutil
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from inference_protocol import InferenceError, make_settings, model_sha256, ncnn_model_info
from inference_worker import ModelRunner


NAMES = ["CUP", "CUP BASE", "CUP HANDLE", "TRAY"]


def manifest(directory, precision="fp16"):
    value = {"schema_version": 1, "input_size": 640, "names": NAMES, "precision": precision,
             "sha256": {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                        for name in ("model.ncnn.param", "model.ncnn.bin")}}
    (directory / "manifest.json").write_text(json.dumps(value))


@pytest.fixture
def export(tmp_path):
    directory = tmp_path / "best_fp16_ncnn_model"
    directory.mkdir()
    (directory / "model.ncnn.param").write_text(
        "7767517\n3 3\nInput input 0 1 in0\nReshape reshape 1 1 in0 out0 0=8400\nSplit split 1 1 out0 out1\n")
    (directory / "model.ncnn.bin").write_bytes(struct.pack("<I", 0x01306B47) + b"test model weights")
    (directory / "metadata.yaml").write_text(yaml.safe_dump({"task": "segment", "imgsz": [640, 640],
        "names": dict(enumerate(NAMES)), "stride": 32, "batch": 1, "channels": 3, "end2end": False}))
    manifest(directory)
    return directory


def test_bundle_identity_is_path_independent_and_binds_all_consumed_files(export, tmp_path):
    original = model_sha256(export)
    copy = tmp_path / "installed_ncnn_model"
    shutil.copytree(export, copy)
    assert model_sha256(copy) == original
    assert ncnn_model_info(copy)["precision"] == "fp16"
    for name in ("model.ncnn.param", "model.ncnn.bin", "metadata.yaml", "manifest.json"):
        shutil.rmtree(copy)
        shutil.copytree(export, copy)
        with (copy / name).open("ab") as stream:
            stream.write(b"\n")
        if name in ("model.ncnn.param", "model.ncnn.bin"):
            with pytest.raises(InferenceError, match="checksum"):
                model_sha256(copy)
            manifest(copy)
        assert model_sha256(copy) != original


@pytest.mark.parametrize("name", ["model.ncnn.param", "model.ncnn.bin", "metadata.yaml", "manifest.json"])
def test_bundle_rejects_missing_or_linked_files(export, tmp_path, name):
    target = tmp_path / name
    (export / name).rename(target)
    with pytest.raises(InferenceError):
        model_sha256(export)
    (export / name).symlink_to(target)
    with pytest.raises(InferenceError):
        model_sha256(export)


@pytest.mark.parametrize("change", [
    {"task": "detect"}, {"imgsz": [320, 320]}, {"names": dict(enumerate(reversed(NAMES)))},
    {"batch": 2}, {"batch": True}, {"channels": 1}, {"stride": 16}, {"end2end": True},
])
def test_bundle_rejects_metadata_that_could_change_runtime_interpretation(export, change):
    file = export / "metadata.yaml"
    value = yaml.safe_load(file.read_text())
    file.write_text(yaml.safe_dump({**value, **change}))
    with pytest.raises(InferenceError, match="metadata"):
        model_sha256(export)


def test_bundle_rejects_invalid_yaml_and_ambiguous_runtime_files(export):
    file = export / "metadata.yaml"
    file.write_text("names: [unterminated")
    with pytest.raises(InferenceError, match="YAML"):
        model_sha256(export)
    (export / "other.param").write_text("unvalidated graph")
    with pytest.raises(InferenceError, match="exactly one"):
        model_sha256(export)


@pytest.mark.parametrize("problem", ["wrong_precision", "wrong_resolution", "wrong_tensor", "wrong_classes"])
def test_bundle_rejects_manifest_graph_or_weight_mismatch(export, problem):
    if problem == "wrong_precision":
        manifest(export, precision="int8")
    elif problem == "wrong_resolution":
        file = export / "model.ncnn.param"
        file.write_text(file.read_text().replace("8400", "2100"))
        manifest(export)
    elif problem == "wrong_tensor":
        file = export / "model.ncnn.param"
        file.write_text(file.read_text().replace("out1", "wrong"))
        manifest(export)
    else:
        file = export / "manifest.json"
        value = json.loads(file.read_text())
        value["names"] = ["CUP", "CUP BASE", "CUP BASE", "TRAY"]
        file.write_text(json.dumps(value))
    with pytest.raises(InferenceError):
        model_sha256(export)


def fake_runtime(monkeypatch, *, nested=False, on_predict=None, names=None):
    net = SimpleNamespace(opt=SimpleNamespace(num_threads=8, use_fp16_storage=True,
                                            use_fp16_arithmetic=True))
    net.clear = Mock()
    def load_file(_path):
        assert net.opt.num_threads == 3
        return 0
    net.load_param = Mock(side_effect=load_file)
    net.load_model = Mock(side_effect=load_file)
    backend = SimpleNamespace(backend=SimpleNamespace(net=net)) if nested else SimpleNamespace(net=net)
    model = SimpleNamespace(names=names if names is not None else dict(enumerate(NAMES)),
                            predictor=None)
    class Predictor:
        def setup_model(self, *args, **kwargs):
            self.model = backend
    model._smart_load = Mock(return_value=Predictor)
    def predict(*args, **kwargs):
        if kwargs.get("predictor") is not None and model.predictor is None:
            model.predictor = kwargs["predictor"]()
            model.predictor.setup_model()
            assert net.opt.num_threads == 3
        return on_predict() if on_predict else [None]
    model.predict = Mock(side_effect=predict)
    load = Mock(return_value=model)
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=load))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=Mock(), set_num_interop_threads=Mock()))
    return load, model, net


@pytest.mark.parametrize("nested", [False, True])
def test_runner_loads_validated_ncnn_and_bounds_threads_without_changing_precision(export, monkeypatch, nested):
    load, model, net = fake_runtime(monkeypatch, nested=nested)
    runner = ModelRunner(export, make_settings(), 3)
    load.assert_called_once_with(str(export), task="segment")
    assert net.opt.num_threads == 3
    net.clear.assert_called_once()
    net.load_param.assert_called_once_with(str(export / "model.ncnn.param"))
    net.load_model.assert_called_once_with(str(export / "model.ncnn.bin"))
    assert net.opt.use_fp16_storage and net.opt.use_fp16_arithmetic
    assert runner.ncnn_info["precision"] == "fp16"
    assert runner.classes == [0, 1, 2]
    assert model.predict.call_args.kwargs["half"] is False  # NCNN accepts FP32 image input.
    assert model.predict.call_args.kwargs["rect"] is False
    assert model.predict.call_args.kwargs["retina_masks"] is True


def test_runner_rejects_wrong_size_before_loading_runtime(export, monkeypatch):
    load, _model, _net = fake_runtime(monkeypatch)
    with pytest.raises(InferenceError, match="image size"):
        ModelRunner(export, make_settings(imgsz=320), 3)
    load.assert_not_called()


def test_runner_checks_loaded_names_and_files_after_actual_ncnn_load(export, monkeypatch):
    fake_runtime(monkeypatch, names={0: "CUP BASE", 1: "CUP", 2: "CUP HANDLE", 3: "TRAY"})
    with pytest.raises(InferenceError, match="Loaded NCNN classes"):
        ModelRunner(export, make_settings(), 3)
    def mutate():
        with (export / "metadata.yaml").open("a") as stream:
            stream.write("\n# changed during warmup\n")
        return [None]
    fake_runtime(monkeypatch, on_predict=mutate)
    with pytest.raises(InferenceError, match="changed while starting"):
        ModelRunner(export, make_settings(), 3)


def test_runner_preserves_single_file_pytorch_loading(tmp_path, monkeypatch):
    weights = tmp_path / "best.pt"
    weights.write_bytes(b"mock weights")
    load, model, _net = fake_runtime(monkeypatch)
    del model.predictor
    runner = ModelRunner(weights, make_settings(), 3)
    assert runner.model_hash == hashlib.sha256(weights.read_bytes()).hexdigest()
    assert runner.ncnn_info is None
    load.assert_called_once_with(str(weights), task="segment")
