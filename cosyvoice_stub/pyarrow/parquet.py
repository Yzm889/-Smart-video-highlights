"""推理不读写 parquet；保留符号避免 import 期报错。"""
def __getattr__(name):
    raise RuntimeError("pyarrow 桩：推理链不读写 parquet")
