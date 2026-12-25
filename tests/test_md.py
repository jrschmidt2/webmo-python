"""Tests for molecular dynamics: submit_job's structure and checkpoint_job, the PDB helpers, and the
MD results helpers. REST and RCSB responses are mocked.

    python -m unittest discover -s tests -v
"""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webmo import WebMOREST, util  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
PDB = ("HEADER    TEST\n"
       "ATOM      1  N   THR A   1      17.047  14.099   3.625  1.00 13.79           N\n"
       "ATOM      2  CA  THR A   1      16.967  12.784   4.338  1.00 10.80           C\n"
       "ATOM      3  N   THR A   2      15.685  12.755   5.133  1.00  9.19           N\n"
       "ATOM      4  N   GLY B   1      15.685  12.755   5.133  1.00  9.19           N\n"
       "HETATM    5 FE   HEM A 201      10.000  10.000  10.000  1.00  9.19          FE\n"
       "HETATM    6  C1  HEM A 201      11.000  10.000  10.000  1.00  9.19           C\n"
       "HETATM    7 ZN    ZN A 202      12.000  10.000  10.000  1.00  9.19          ZN\n"
       "HETATM    8  O   HOH A 301      13.000  10.000  10.000  1.00  9.19           O\n"
       "HETATM    9  O   HOH A 302      14.000  10.000  10.000  1.00  9.19           O\n"
       "ENDMDL\n"
       "ATOM     10  N   THR A   1      17.047  14.099   3.625  1.00 13.79           N\n"
       "END\n")
MMCIF = "data_1CRN\n_atom_site.group_PDB\n_atom_site.id\nATOM 1 N\n"


class FakeResponse:
    def __init__(self, status, data=None, text=None):
        self.status_code = status
        self._data = data
        self.text = text if text is not None else json.dumps(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError("%d" % self.status_code, response=self)


def make_rest():
    rest = WebMOREST.__new__(WebMOREST)
    rest._base_url = "https://webmo.example/rest.cgi"
    rest._username, rest._token, rest._timeout = "alice", "tok", None
    rest._auth_headers_value = None
    return rest


class SubmitTest(unittest.TestCase):
    def submit(self, **kwargs):
        rest = make_rest()
        with mock.patch.object(WebMOREST, "_auth", new_callable=mock.PropertyMock, return_value={}), \
                mock.patch.object(WebMOREST, "_auth_headers", new_callable=mock.PropertyMock, return_value={}), \
                mock.patch("webmo.webmo_rest.requests.post",
                           return_value=FakeResponse(200, {"jobNumber": 42})) as post:
            self.assertEqual(rest.submit_job("crambin", "; input", "gromacs", **kwargs), 42)
        return post.call_args.kwargs["data"]

    def test_structure_and_checkpoint_job_are_sent_when_given(self):
        data = self.submit(structure=PDB, checkpoint_job=7)
        self.assertEqual(data["structure"], PDB)
        self.assertEqual(data["checkpointFile"], "7")

    def test_request_is_unchanged_without_them(self):
        data = self.submit()
        self.assertNotIn("structure", data)
        self.assertNotIn("checkpointFile", data)
        self.assertEqual((data["jobName"], data["engine"], data["inputFile"]), ("crambin", "gromacs", "; input"))


class PdbTest(unittest.TestCase):
    def test_is_pdb_text(self):
        self.assertTrue(util.is_pdb_text(PDB))
        self.assertFalse(util.is_pdb_text(MMCIF))
        self.assertFalse(util.is_pdb_text("C 0.0 0.0 0.0"))
        self.assertFalse(util.is_pdb_text(None))

    def test_contents_of_the_first_model(self):
        self.assertEqual(util.pdb_contents(PDB), {"atoms": 9, "chains": {"A": 2, "B": 1},
                                                  "hetero": {"HEM": 1, "ZN": 1, "HOH": 2}})

    def test_from_id(self):
        with mock.patch("requests.get", return_value=FakeResponse(200, text=PDB)) as get:
            self.assertEqual(util.pdb_from_id(" 1crn "), PDB)
        self.assertEqual(get.call_args.args[0], "https://files.rcsb.org/download/1CRN.pdb")

    def test_extended_id(self):
        with mock.patch("requests.get", return_value=FakeResponse(200, text=PDB)) as get:
            util.pdb_from_id("pdb_00001crn")
        self.assertEqual(get.call_args.args[0], "https://files.rcsb.org/download/PDB_00001CRN.pdb")

    def test_mmcif_only_entry_is_refused(self):
        with mock.patch("requests.get", return_value=FakeResponse(404, text="Not Found")):
            with self.assertRaisesRegex(ValueError, "mmCIF"):
                util.pdb_from_id("4v6x")

    def test_bad_id_is_refused_before_any_request(self):
        with mock.patch("requests.get") as get:
            for bad in ("../x", "crambin", "", "1crn.pdb"):
                with self.assertRaises(ValueError):
                    util.pdb_from_id(bad)
        get.assert_not_called()

    def test_non_pdb_body_is_refused(self):
        with mock.patch("requests.get", return_value=FakeResponse(200, text="<html>error</html>")):
            with self.assertRaisesRegex(ValueError, "did not return a PDB file"):
                util.pdb_from_id("1crn")


class MdResultsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(FIXTURES, "md_results.json")) as f:
            cls.results = json.load(f)
        cls.md = cls.results["properties"]["molecular_dynamics"]

    def test_summary_leaves_out_series_data(self):
        summary = util.get_md_summary(self.results)
        self.assertEqual(summary["engine"], self.md["engine"])
        self.assertEqual(set(summary["series"]), set(self.md["series"]))
        for name, series in summary["series"].items():
            self.assertEqual(series["columns"], self.md["series"][name]["column_order"])
            self.assertEqual(set(series), {"columns", "units", "rows", "every"})
        self.assertNotIn("series", self.results["properties"]["molecular_dynamics"]["series"])

    def test_summary_of_a_job_that_is_not_md(self):
        self.assertIsNone(util.get_md_summary({"properties": {"rhf_energy": {"value": -76.0}}}))

    def test_series_by_column_in_order(self):
        name = sorted(self.md["series"])[0]
        series = util.get_md_series(self.results, name)
        self.assertEqual(list(series["columns"]), self.md["series"][name]["column_order"])
        lengths = {len(values) for values in series["columns"].values()}
        self.assertEqual(len(lengths), 1, "every column has one value per row")
        self.assertEqual(series["units"], self.md["series"][name]["units"])

    def test_empty_values_stay_none(self):
        results = {"properties": {"molecular_dynamics": {"series": {"energies": {
            "columns": {"time": [0, 1], "pressure": [None, 1.5]}, "column_order": ["time", "pressure"],
            "units": {"time": "ps"}, "rows": 2, "every": 1}}}}}
        self.assertEqual(util.get_md_series(results, "energies")["columns"]["pressure"], [None, 1.5])

    def test_as_dataframe(self):
        try:
            import pandas  # noqa: F401
        except ImportError:
            with mock.patch.dict(sys.modules, {"pandas": None}):
                with self.assertRaisesRegex(ImportError, "pip install pandas"):
                    util.get_md_series(self.results, "energies", as_dataframe=True)
            return
        frame = util.get_md_series(self.results, "energies", as_dataframe=True)
        self.assertEqual(list(frame.columns), self.md["series"]["energies"]["column_order"])
        self.assertEqual(frame.attrs["units"]["temperature"], "K")

    def test_unknown_series(self):
        with self.assertRaisesRegex(KeyError, "the job has"):
            util.get_md_series(self.results, "nonexistent")
        with self.assertRaisesRegex(KeyError, "no molecular dynamics"):
            util.get_md_series({"properties": {}}, "energies")


if __name__ == "__main__":
    unittest.main()
