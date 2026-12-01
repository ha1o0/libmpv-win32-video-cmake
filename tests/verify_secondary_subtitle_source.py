#!/usr/bin/env python3
"""Fail before compiling an old mpv checkout or an incomplete layout patch."""
import argparse
from pathlib import Path


def verify(source):
    required = {
        'options/options.c': ('"secondary-sub-style"', '"secondary-sub-position"',
                              '"secondary-sub-gap"'),
        'sub/osd.c': ('position_secondary_subtitle(',),
        'sub/secondary_layout.c': ('secondary_layout(',),
        'meson.build': ("'sub/secondary_layout.c'",),
    }
    for name, markers in required.items():
        path = source / name
        if not path.is_file():
            raise ValueError('Update mpv zcopy: missing ' + name)
        text = path.read_text(encoding='utf8')
        for marker in markers:
            if marker not in text:
                raise ValueError('Update mpv zcopy: {} is missing {}'.format(name, marker))
    print('Verified secondary subtitle source: {}'.format(source))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    verify(parser.parse_args().source)
