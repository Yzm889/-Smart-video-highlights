"""最小桩：Tokenizer 只提供 CosyVoice import 期会用到的符号。"""


class Tokenizer:
    def __init__(self, *a, **k):
        self.n_vocab = 51865
        self.sot = 50257
        self.eot = 50256
        self.no_speech = 50362

    def encode(self, text, **k):
        return []

    def decode(self, tokens, **k):
        return ''

    def sot_sequence(self, *a, **k):
        return [self.sot]


def get_tokenizer(*a, **k):
    return Tokenizer()
