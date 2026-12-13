"""Reuse B's pinned scalar reference unchanged for an actual model tile."""
from pathlib import Path
import argparse
import hashlib

ROOT = Path(__file__).resolve().parents[3]
B = ROOT/'hw/linear_B_received/qwen3_4b_fused_235f8a7c'
PINS = {'tb_w4a8_mlp_4b.cpp':'0d8caadf889a25b1faa8886a4682188d748cb610dd4a01eb0ea929a553d4ada0',
        'w4a8_mlp.hpp':'7ac0f5a12cf8433a8cb2abc9aa6978c3724a81730a408d8e743f248ccbf8bdeb'}


def prepare(destination):
    source={}
    for name,pin in PINS.items():
        raw=(B/name).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=pin:
            raise ValueError('B reference changed: '+name)
        source[name]=raw.decode()
    header=source['w4a8_mlp.hpp']
    constants=header[header.index('namespace mlp_batch {'):header.index('using WeightWord')]
    status=header[header.index('enum Status'):header.index('// 权重与 scale')]
    definitions='#include <cstdint>\n'+constants+status
    scalar=source['tb_w4a8_mlp_4b.cpp'].split('\nint main(',1)[0]
    scalar=scalar.replace('#include "w4a8_mlp.hpp"',definitions)
    cli=Path(__file__).with_name('reference_main.cpp').read_text(encoding='utf-8')
    destination.write_text(scalar+'\n'+cli,encoding='utf-8',newline='\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination',type=Path)
    prepare(parser.parse_args().destination)
