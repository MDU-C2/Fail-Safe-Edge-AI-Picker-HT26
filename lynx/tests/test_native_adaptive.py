"""Bounded geometry-only transport; actual geometry parity is also compiled in C++."""
import copy
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from lynx.native_perception import NativePerception
from lynx.native_transport import InferenceError


@pytest.fixture
def adaptive_worker(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text('''import json,struct,sys
mode=sys.argv[1]
def send(i,value):
 data=json.dumps(value).encode()
 sys.stdout.buffer.write(struct.pack('<4sIIII',b'LNXR',i,0,len(data),0)+data)
 sys.stdout.buffer.flush()
send(0,{'ready':True,'protocol_version':1,'perception_version':2,'input_size':640,
        'classes_count':4,'max_detections':32,'depth_calibration_version':1,
        'adaptive_depth_version':0 if mode=='old' else 1})
while True:
 header=sys.stdin.buffer.read(32)
 if not header: break
 magic,i,w,h,rgb,n,size,reserved=struct.unpack('<4sIIIIIII',header)
 assert magic==b'LNXD' and rgb==0 and n==3 and reserved==0
 config=json.loads(sys.stdin.buffer.read(size))
 assert config['adaptive_previous_objects']==[]
 for expected in (3,4,5):
  assert sys.stdin.buffer.read(w*h*2)==bytes([expected])*(w*h*2)
 # Next request must start immediately: there is no RGB payload to consume.
 send(i,{'width':w,'height':h,'perception_version':2,'adaptive_depth_version':1,
         'geometry_only':mode!='infer','inference_ms':8 if mode=='time' else 7,
         'objects':[], 'slots':[{'id':2,'state':'unknown'}]})
''')
    model = SimpleNamespace(param=Path("unused"), weights=Path("unused"), input_size=640,
                            names=("CUP", "CUP BASE", "CUP HANDLE", "TRAY"))
    workers = []
    def create(mode="ok"):
        worker = NativePerception("unused", model, command=[sys.executable, str(script), mode], timeout=1)
        workers.append(worker)
        return worker
    yield create
    for worker in workers:
        worker.close()


CONFIG = {"intrinsics": {"width": 3, "height": 2}, "grid_snapshot": {"locations": [{"id": 2}]}}
PREVIOUS = {"width": 3, "height": 2, "perception_version": 2, "inference_ms": 7,
            "objects": [], "slots": [{"id": 2, "state": "unknown"}]}


def test_geometry_only_stream_consumes_extras_without_rgb_and_remains_reusable(adaptive_worker):
    worker = adaptive_worker()
    original = copy.deepcopy(PREVIOUS)
    matched = bytes([3])*12
    for _ in range(2):
        extra = [bytes([4])*12, bytes([5])*12]
        result = worker.extend_observation(PREVIOUS, extra, matched, CONFIG)
        assert extra == [] and matched == bytes([3])*12
        assert result["geometry_only"] and result["inference_ms"] == 7
        assert PREVIOUS == original and worker.process.poll() is None


def test_old_binary_rejected_before_streaming_any_request(adaptive_worker):
    worker = adaptive_worker("old")
    with pytest.raises(InferenceError, match="updated native worker"):
        worker.require_adaptive_depth()
    assert worker.sequence == 0
    assert worker.process.poll() is None


@pytest.mark.parametrize("mode", ["infer", "time"])
def test_geometry_continuation_cannot_claim_another_inference(adaptive_worker, mode):
    worker = adaptive_worker(mode)
    with pytest.raises(InferenceError, match="original observation"):
        worker.extend_observation(PREVIOUS, [bytes([4])*12, bytes([5])*12], bytes([3])*12, CONFIG)
    assert worker.process.poll() is not None
