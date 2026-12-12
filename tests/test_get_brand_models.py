import importlib.util
import unittest

HAS_SELENIUM = importlib.util.find_spec("selenium") is not None


@unittest.skipUnless(HAS_SELENIUM, "get_brand_models imports selenium")
class ModelNameTest(unittest.TestCase):
    """CarDekho lists some models with the brand in front ("MG Astor" under MG); overview URLs
    are /overview/MG_Astor/..., so a prefixed name builds a dead MG_MG_Astor link."""

    def setUp(self):
        from get_brand_models import model_name

        self.model_name = model_name

    def test_strips_brand_prefix(self):
        self.assertEqual(self.model_name("MG", "MG Astor"), "Astor")
        self.assertEqual(self.model_name("MG", "MG Comet EV"), "Comet EV")
        self.assertEqual(self.model_name("Blinq", "Blinq RYDE"), "RYDE")

    def test_leaves_unprefixed_names(self):
        self.assertEqual(self.model_name("Maruti", "Alto K10"), "Alto K10")
        self.assertEqual(self.model_name("Mini", "Cooper S"), "Cooper S")
        self.assertEqual(self.model_name("Land Rover", "Range Rover"), "Range Rover")

    def test_only_whole_word_prefix(self):
        self.assertEqual(self.model_name("Kia", "Kiara"), "Kiara")

    def test_never_returns_empty(self):
        self.assertEqual(self.model_name("Tesla", "Tesla"), "Tesla")


if __name__ == "__main__":
    unittest.main()
