#!/usr/bin/env python3
"""Downloads the local server's models to ~/.intercom/models (or $INTERCOM_MODELS), at exact versions.

    python fetch_models.py [--turbo]

2.6 GB on disk, and 3 GB more with the Turbo voice. Files already there are skipped.
"""

import hashlib
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engines import MODELS  # noqa: E402

SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
PARAKEET = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"

# (url, archive or None, {path under MODELS: sha256})
FILES = [
    (f"{SHERPA}/asr-models/silero_vad.onnx", None, {
        "silero_vad.onnx": "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"}),
    ("https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx", None, {
        "smart-turn-v3.2-cpu.onnx": "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f"}),
    (f"{SHERPA}/asr-models/{PARAKEET}.tar.bz2", PARAKEET, {
        f"{PARAKEET}/encoder.int8.onnx": "92a10bd9c23936ea0566c29f963bc57c2a5df4261b6a8921c39abea66557ca8b",
        f"{PARAKEET}/decoder.int8.onnx": "4d097bae3bac5c96018d5293ba39f1b657296102b142affda40378f38b020f41",
        f"{PARAKEET}/joiner.int8.onnx": "77a29f3e5ac7d37074e0af465391b80f314015d5b97f0f90c6c7767f1d56f428",
        f"{PARAKEET}/tokens.txt": "ec182b70dd42113aff6c5372c75cac58c952443eb22322f57bbd7f53977d497d"}),
]

# Pinned to a commit, which fixes every file's hash.
CHATTERBOX = {"nano": "71ccd1d0081b430592cea481f4307e764e07bc64",
              "turbo": "749d1c1a46eb10492095d68fbcf55691ccf137cd"}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def good(rel, digest):
    path = os.path.join(MODELS, rel)
    return os.path.exists(path) and sha256(path) == digest


def main():
    os.makedirs(MODELS, exist_ok=True)
    for url, archive, files in FILES:
        if all(good(rel, d) for rel, d in files.items()):
            print(f"ok    {', '.join(files)}")
            continue
        print(f"fetch {url}", flush=True)
        with tempfile.TemporaryDirectory(dir=MODELS) as tmp:
            dl = os.path.join(tmp, os.path.basename(url))
            urllib.request.urlretrieve(url, dl)
            if archive:
                with tarfile.open(dl) as tar:
                    tar.extractall(tmp, filter="data")
                shutil.rmtree(os.path.join(MODELS, archive), ignore_errors=True)
                shutil.move(os.path.join(tmp, archive), os.path.join(MODELS, archive))
            else:
                shutil.move(dl, os.path.join(MODELS, next(iter(files))))
        bad = [rel for rel, d in files.items() if not good(rel, d)]
        if bad:
            sys.exit(f"sha256 mismatch: {', '.join(bad)} -- delete them and run this again")
    from huggingface_hub import snapshot_download
    for size in ("nano", "turbo") if "--turbo" in sys.argv else ("nano",):
        print(f"fetch chatterbox-{size}", flush=True)
        snapshot_download(f"ResembleAI/chatterbox-{size}", revision=CHATTERBOX[size],
                          local_dir=os.path.join(MODELS, f"chatterbox-{size}"),
                          allow_patterns=["t3_*.safetensors", "s3gen_meanflow.safetensors", "ve.safetensors",
                                          "conds.pt", "*.json", "merges.txt"])
    print(f"models are in {MODELS}")


if __name__ == "__main__":
    main()
