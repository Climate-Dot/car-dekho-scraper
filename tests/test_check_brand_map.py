import unittest

from check_brand_map import check_brand_map


def brand_map(models_per_brand):
    return {brand: {f"{brand} M{i}": ["V1 (Petrol) 6.00 Lakh*"] for i in range(n)}
            for brand, n in models_per_brand.items()}


class CheckBrandMapTest(unittest.TestCase):
    def test_similar_map_passes(self):
        old = brand_map({"Maruti": 24, "Tata": 17, "Kia": 10})
        new = brand_map({"Maruti": 25, "Tata": 16, "Kia": 10})
        self.assertEqual(check_brand_map(old, new), [])

    def test_map_with_far_fewer_models_fails(self):
        old = brand_map({"Maruti": 24, "Tata": 17, "Kia": 10})
        new = brand_map({"Maruti": 24, "Tata": 2, "Kia": 2})      # 51 -> 28 models
        problems = check_brand_map(old, new)
        self.assertTrue(any(p.startswith("new map has 28 models vs 51") for p in problems), problems)

    def test_map_with_far_fewer_brands_fails(self):
        old = brand_map({f"B{i}": 1 for i in range(40)})
        new = brand_map({f"B{i}": 1 for i in range(20)})
        self.assertTrue(any("brands" in p for p in check_brand_map(old, new)))

    def test_map_whose_variant_lists_came_back_empty_fails(self):
        old = brand_map({"Maruti": 24, "Tata": 17, "Kia": 10})
        new = {b: {m: [] for m in models} for b, models in old.items()}   # same models, no variants
        problems = check_brand_map(old, new)
        self.assertTrue(any("variants" in p for p in problems), problems)

    def test_empty_new_map_fails(self):
        self.assertTrue(check_brand_map(brand_map({"Maruti": 3}), {}))


if __name__ == "__main__":
    unittest.main()
