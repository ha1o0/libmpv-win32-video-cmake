import tempfile
import unittest
from pathlib import Path
from verify_secondary_subtitle_source import verify


class SecondarySourceTests(unittest.TestCase):
    def test_old_or_incomplete_sources_fail_before_compilation(self):
        files = {
            'options/options.c': '"secondary-sub-style" "secondary-sub-position" "secondary-sub-gap"',
            'sub/osd.c': 'position_secondary_subtitle(',
            'sub/secondary_layout.c': 'secondary_layout(',
            'meson.build': "'sub/secondary_layout.c'",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            verify(root)
            for name, content in files.items():
                path = root / name
                path.unlink()
                with self.subTest(file=name), self.assertRaisesRegex(ValueError, 'missing'):
                    verify(root)
                path.write_text(content)
            (root / 'options/options.c').write_text('"secondary-sub-style"')
            with self.assertRaisesRegex(ValueError, 'secondary-sub-position'):
                verify(root)


if __name__ == '__main__':
    unittest.main()
