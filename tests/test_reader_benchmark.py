import codecs
from pathlib import Path
import tempfile
import unittest

from src.reader_benchmark import measure_reader, measure_writes
from src.loan_reader import load_schema


class BenchmarkTests(unittest.TestCase):
    def test_buffer_adapter_preserves_all_parsed_outputs(self):
        schema = load_schema()
        row = ['']*113
        row[1:3] = ['000000000001','012025']
        cases = [codecs.BOM_UTF8+('|'.join(row)+'\r\na|b\n').encode(),
                 b'\xff\n'+('|'.join(row)).encode(), b'x'*65537]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'sample.csv'
            for data in cases:
                path.write_bytes(data)
                a = measure_reader(path,10,schema)
                b = measure_reader(path,10,schema,buffered=True)
                self.assertEqual(a['counts'],b['counts'])
                self.assertEqual(a['parsed_equivalence_sha256'],b['parsed_equivalence_sha256'])
            path.write_bytes(('|'.join(row)+'\n') .encode()*3)
            for buffered in (False,True):
                self.assertEqual(measure_reader(path,1,schema,buffered=buffered)['counts']['records'],1)

    def test_write_benchmarks_check_counts_and_integrity(self):
        rows = [('000000000001',24300,None,None,0,None,None,'empty',0,0,'valid',b'x')]*3
        with tempfile.TemporaryDirectory() as d:
            for batch in (False,True):
                result=measure_writes(Path(d)/f'{batch}.sqlite',rows,batch)
                self.assertEqual(result['rows'],3)


if __name__ == '__main__':
    unittest.main()
