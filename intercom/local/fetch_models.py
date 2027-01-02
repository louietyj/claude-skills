#!/usr/bin/env python3
"""Downloads the local server's models to ~/.intercom/models (or $INTERCOM_MODELS), at exact versions.

    python fetch_models.py [--turbo]

2.6 GB on disk, 2.6 GB more on Apple silicon (Cohere Transcribe 2), and 3 GB more with the Turbo voice.
Files already there are skipped.
"""

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engines import MODELS, FinalStt  # noqa: E402

SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
PARAKEET = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
FIREREDVAD = ("https://raw.githubusercontent.com/FireRedTeam/FireRedVAD/"
              "c30ec49e8cc69642b0ee65362eba11b9d11c6e54/pretrained_models/onnx_models")

# (url, archive or None, {path under MODELS: sha256})
FILES = [
    (f"{FIREREDVAD}/fireredvad_stream_vad_with_cache.onnx", None, {
        "fireredvad/fireredvad_stream_vad_with_cache.onnx":
            "b3c97836130dc34fc32d56fab551e88cf9454511de2b3c250a5e6578dee74b93"}),
    (f"{FIREREDVAD}/cmvn.ark", None, {
        "fireredvad/cmvn.ark": "c87f6f13edf0f0ec7535ddfc9cc3387d9268cb234b70182d566c5e2edf3ca473"}),
    (f"{SHERPA}/asr-models/{PARAKEET}.tar.bz2", PARAKEET, {
        f"{PARAKEET}/encoder.int8.onnx": "92a10bd9c23936ea0566c29f963bc57c2a5df4261b6a8921c39abea66557ca8b",
        f"{PARAKEET}/decoder.int8.onnx": "4d097bae3bac5c96018d5293ba39f1b657296102b142affda40378f38b020f41",
        f"{PARAKEET}/joiner.int8.onnx": "77a29f3e5ac7d37074e0af465391b80f314015d5b97f0f90c6c7767f1d56f428",
        f"{PARAKEET}/tokens.txt": "ec182b70dd42113aff6c5372c75cac58c952443eb22322f57bbd7f53977d497d"}),
]

# Pinned to a commit, which fixes every file's hash.
CHATTERBOX = {"nano": "71ccd1d0081b430592cea481f4307e764e07bc64",
              "turbo": "749d1c1a46eb10492095d68fbcf55691ccf137cd"}
COHERE = "062c60e1cbad7fdb2591235b569fb8ba6b709f8b"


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
                dest = os.path.join(MODELS, next(iter(files)))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(dl, dest)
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
    if (sys.platform, platform.machine()) == ("darwin", "arm64"):
        print("fetch cohere-transcribe-2.0", flush=True)
        snapshot_download("mlx-community/cohere-transcribe-2.0-8bit", revision=COHERE, local_dir=FinalStt.DIR)
    print(f"models are in {MODELS}")


if __name__ == "__main__":
    main()
