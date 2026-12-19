import unittest

from core.names import author_key, is_organization, normalize_authors, normalize_venue


class AuthorNamesTest(unittest.TestCase):
    def test_missing_values(self):
        for value in (None, "", " \t ", []):
            self.assertEqual(normalize_authors(value), "")
            self.assertEqual(author_key(value), "")
            self.assertEqual(normalize_venue(value), "")
            self.assertFalse(is_organization(value))

    def test_mixed_separators_and_name_order(self):
        for raw, expected in [
            (" ;;张三； 李四、 王五 ；", "张三; 李四; 王五"),
            ("Li Wei AND Smith,Bob；张三、李四", "Li Wei; Smith, Bob; 张三; 李四"),
            ("J. Doe & A. B. Chen", "J. Doe; A. B. Chen"),
            ("John Smith, and Li Ming", "John Smith; Li Ming"),
            ("Liu，Yang and de la Cruz ,  Juan", "Liu, Yang; de la Cruz, Juan"),
            ("von Last, Jr., First and Li Wei and Li Wei", "von Last, Jr., First; Li Wei; Li Wei"),
            ("王 明; O’Neill, Anne-Marie; Sanderson", "王 明; O’Neill, Anne-Marie; Sanderson"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_authors(raw), expected)
                self.assertEqual(normalize_authors(expected), expected)
                self.assertEqual(author_key(raw), author_key(expected))

    def test_organizations_and_nested_bibtex_groups(self):
        for name in [
            "National Institute of Standards and Technology",
            "中国科学院自动化研究所",
            "University of California, Berkeley",
            "The ATLAS Collaboration",
            "Bill & Melinda Gates Foundation",
            "Johnson & Johnson",
            "{Data and {AI}; Technology}",
        ]:
            with self.subTest(name=name):
                self.assertTrue(is_organization(name))
                self.assertEqual(normalize_authors(name + "；李明"), name + "; 李明")
        self.assertFalse(is_organization("Ming Li"))
        self.assertEqual(author_key("University of California, Berkeley"),
                         "university of california, berkeley")
        self.assertEqual(normalize_authors("{Research and Development} and Li, Ming"),
                         "{Research and Development}; Li, Ming")
        self.assertEqual(author_key("{Research and Development} and Li, Ming"),
                         "research and development")

    def test_first_author_key(self):
        for raw, expected in [
            ("Ｍｉｎｇ Li and John Doe", "ming li"),
            ("Li, Ming; A. A. Example", "ming li"),
            ("Liu, Y.", "y liu"),
            ("de la Cruz, Juan", "juan de la cruz"),
            ("刘 洋；王 明", "刘洋"),
        ]:
            self.assertEqual(author_key(raw), expected)
        self.assertNotEqual(author_key("Liu, Y."), author_key("Yang Liu"))
        self.assertNotEqual(author_key("Li Ming"), author_key("Ming Li"))
        for raw in ("Anonymous; Li Wei", "未知作者", "n/a", "?", "A."):
            self.assertEqual(author_key(raw), "")


class VenueNamesTest(unittest.TestCase):
    def test_exact_aliases_and_full_titles(self):
        for raw, expected in [
            ("IEEE   Trans.\nPower Syst.", "IEEE Transactions on Power Systems"),
            ("IEEE Trans. on Power Syst.", "IEEE Transactions on Power Systems"),
            ("ieee trans smart grid", "IEEE Transactions on Smart Grid"),
            ("IEEE Trans. Inf. Forensics Security", "IEEE Transactions on Information Forensics and Security"),
            ("IEEE Transactions on Information Forensics & Security", "IEEE Transactions on Information Forensics and Security"),
            ("IEEE Trans. Ind. Informat.", "IEEE Transactions on Industrial Informatics"),
            ("PNAS", "Proceedings of the National Academy of Sciences"),
            ("jacs", "Journal of the American Chemical Society"),
            ("Nat. Commun.", "Nature Communications"),
            ("IEEE ACCESS", "IEEE Access"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_venue(raw), expected)
                self.assertEqual(normalize_venue(expected), expected)

    def test_unknown_or_partial_name_preserves_case_and_punctuation(self):
        for name in ("IEEE", "IEEE Trans.", "Elsevier", "TIM", "KBS", "会议（2025）",
                     "2024 IEEE TIFS", "Nat. Commun. Letters", "Access", "aBc & Def."):
            self.assertEqual(normalize_venue("  " + name.replace(" ", "\t  ") + "\n"), name)
