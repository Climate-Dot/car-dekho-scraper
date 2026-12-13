"""Each snapshot's files live together in Blob under a folder named by the snapshot date."""
import importlib.util
import unittest

from ingest_variant_specs import select_latest_files

HAS_SELENIUM = importlib.util.find_spec("selenium") is not None


@unittest.skipUnless(HAS_SELENIUM, "get_variant_features imports selenium")
class ArchiveBlobNameTest(unittest.TestCase):
    def setUp(self):
        from get_variant_features import archive_blob_name

        self.archive_blob_name = archive_blob_name

    def test_brand_file_goes_in_its_snapshot_folder(self):
        self.assertEqual(self.archive_blob_name("MG_2026-12-12.json"), "2026-12-12/MG_2026-12-12.json")
        self.assertEqual(
            self.archive_blob_name("Land_Rover_2027-01-01.json"), "2027-01-01/Land_Rover_2027-01-01.json"
        )

    def test_body_types_file_goes_in_its_snapshot_folder(self):
        self.assertEqual(
            self.archive_blob_name("body_types_2026-12-12.json"), "2026-12-12/body_types_2026-12-12.json"
        )

    def test_undated_name_is_left_alone(self):
        self.assertEqual(self.archive_blob_name("variant_features.json"), "variant_features.json")


class ReadArchivedLayoutTest(unittest.TestCase):
    def test_loader_reads_dated_folders(self):
        names = [
            "2026-02-14/MG_2026-02-14.json",
            "2026-12-12/MG_2026-12-12.json",
            "2026-12-12/Tata_2026-12-12.json",
            "2026-12-12/body_types_2026-12-12.json",
        ]
        brand_files, body_types = select_latest_files(names, "2026-12-12")
        self.assertEqual(
            brand_files,
            {
                "MG": ("2026-12-12/MG_2026-12-12.json", "2026-12-12"),
                "Tata": ("2026-12-12/Tata_2026-12-12.json", "2026-12-12"),
            },
        )
        self.assertEqual(body_types, "2026-12-12/body_types_2026-12-12.json")

    def test_old_root_file_and_its_archived_copy_count_once(self):
        names = ["2026-02-14/MG_2026-02-14.json", "MG_2026-02-14.json", "Tata_2026-02-14.json"]
        brand_files, _ = select_latest_files(names, None, before="2026-12-12")
        self.assertEqual(sorted(brand_files), ["MG", "Tata"])
        self.assertEqual(brand_files["MG"][1], "2026-02-14")


if __name__ == "__main__":
    unittest.main()
