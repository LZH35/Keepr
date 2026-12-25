"""安装本机长视频识别和中文标点模型。可指定已下载压缩包所在目录。"""

import hashlib
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1] / ".transcription-models"
RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"


def install(category, archive, digest, folder, files):
    target = ROOT / folder
    if all((target / name).is_file() for name in files.values()):
        print(f"{folder} 已安装")
        return
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        directory = Path(temp)
        filename = archive + ".tar.bz2"
        if len(sys.argv) > 1:
            package = Path(sys.argv[1]) / filename
        else:
            package = directory / filename
            print(f"正在下载 {filename}…", flush=True)
            with urlopen(f"{RELEASES}/{category}/{filename}", timeout=90) as response, package.open("wb") as output:
                shutil.copyfileobj(response, output)
        checksum = hashlib.sha256()
        with package.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                checksum.update(block)
        if checksum.hexdigest() != digest:
            raise ValueError(f"{filename} 校验失败，请重新下载。")
        with tarfile.open(package, "r|bz2") as bundle:
            for entry in bundle:
                if entry.isfile() and entry.name.startswith(archive + "/"):
                    name = files.get(entry.name[len(archive) + 1:])
                    if name:
                        with bundle.extractfile(entry) as source, (directory / name).open("wb") as output:
                            shutil.copyfileobj(source, output)
        if not all((directory / name).is_file() for name in files.values()):
            raise ValueError(f"{filename} 内容不完整。")
        target.mkdir(exist_ok=True)
        for name in files.values():
            (directory / name).replace(target / name)
        print(f"{folder} 安装完成")


if __name__ == "__main__":
    ROOT.mkdir(exist_ok=True)
    install("asr-models", "sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
            "5d02c36d7b44e886b7c8f0d8e051f8713acab96c264bb6ef9e718be39a6a2224", "x-asr-zh-en",
            {"encoder-epoch-99-avg-1.int8.onnx": "encoder.onnx", "decoder-epoch-99-avg-1.onnx": "decoder.onnx",
             "joiner-epoch-99-avg-1.int8.onnx": "joiner.onnx", "tokens.txt": "tokens.txt"})
    install("punctuation-models", "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8",
            "c0d5aa5f8eeb686032345e180bedf39319dc2e0556781c6264bcadba8328a6e1", "punct-ct-zh-en",
            {"model.int8.onnx": "model.int8.onnx"})
