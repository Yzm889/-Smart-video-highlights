"""最小桩：pyworld 只在训练期提取 F0，CosyVoice3 推理不调用。"""
def __getattr__(name):
    raise RuntimeError("pyworld 桩：推理链不提取 F0")
