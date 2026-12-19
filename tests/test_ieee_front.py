"""生成虚构的排版片段，确保离线题录不把引用、下载时间或图号当作出版信息。"""
import unittest

import fitz

from core.ieee_front import extract_ieee_front


class IEEEFrontTests(unittest.TestCase):
    def setUp(self):
        self.doc = fitz.open()
        self.addCleanup(self.doc.close)
        self.first = self.doc.new_page(width=600, height=800)

    def journal_header(self):
        self.first.insert_text((190, 37), "IEEE JOURNAL OF EXAMPLES, VOL. 24, NO. 7, JULY 2023", fontsize=8)
        self.first.insert_text((60, 93), "Recovering Patterns from", fontsize=21)
        self.first.insert_text((132, 118), "Weather Maps", fontsize=21)
        self.first.insert_text((64, 153), "Jane Doe", fontsize=11)
        self.first.insert_text((124, 153), ", Senior Member, IEEE, Akira Lee,", fontsize=11)
        self.first.insert_text((82, 169), "and Pat Smith, Fellow, IEEE", fontsize=11)
        self.first.insert_text((50, 200), "Abstract: See the dataset DOI: 10.1109/relation.888.", fontsize=9)

    def test_journal_split_title_member_grades_and_validated_folios(self):
        self.journal_header()
        self.doc.set_metadata({"subject": "IEEE Journal of Examples;2023;24;7;10.1109/JEX.2022.12345"})
        self.first.insert_text((30, 37), "312", fontsize=8)
        self.first.insert_text((60, 710), "Digital Object Identifier 10.1109/jex.2022.12345", fontsize=8)
        self.first.insert_text((60, 780), "Downloaded on August 7, 2025 from IEEE Xplore.", fontsize=7)
        last = self.doc.new_page(width=600, height=800)
        last.insert_text((540, 38), "313", fontsize=8)
        last.insert_text((40, 203), "DOI: 10.1109/other.33")
        self.assertEqual(extract_ieee_front(self.doc), {
            "title": "Recovering Patterns from Weather Maps",
            "authors": "Jane Doe; Akira Lee; Pat Smith",
            "venue": "IEEE Journal of Examples", "year": 2023, "volume": "24",
            "issue": "7", "pages": "312-313", "doi": "10.1109/jex.2022.12345",
        })

    def test_conference_subject_and_title_footnote(self):
        self.doc.set_metadata({
            "title": "Letters &amp; Signals<sup>*</sup>",
            "author": "Fran Doe; Alex Smith",
            "subject": "2024 Symposium on Examples;2024; ; ;10.1109/EXAMPLE52.2024.123",
        })
        self.first.insert_text((65, 90), "Letters & Signals*", fontsize=19)
        self.first.insert_text((270, 755), "231", fontsize=8)
        last = self.doc.new_page(width=600, height=800)
        last.insert_text((270, 755), "234", fontsize=8)
        last.insert_text((270, 366), "232", fontsize=8)
        self.assertEqual(extract_ieee_front(self.doc), {
            "title": "Letters & Signals", "authors": "Fran Doe; Alex Smith",
            "venue": "2024 Symposium on Examples", "year": 2024,
            "doi": "10.1109/example52.2024.123",
        })

    def test_conference_without_metadata_uses_vertical_imprint_and_author_columns(self):
        self.first.insert_text((70, 100), "Topics in Map Design", fontsize=18)
        self.first.insert_text((70, 140), "Sam North", fontsize=11)
        self.first.insert_text((300, 140), "Rae South", fontsize=11)
        self.first.insert_text((60, 158), "Department of Illustration", fontsize=9)
        self.first.insert_text((62, 209), "Abstract: Example", fontsize=9)
        self.first.insert_text((16, 740), "2021 Map Conference | ISBN 000 IEEE | DOI: 10.1109/MAP.55",
                               fontsize=8, rotate=90)
        fields = extract_ieee_front(self.doc)
        self.assertEqual(fields["venue"], "2021 Map Conference")
        self.assertEqual(fields["year"], 2021)
        self.assertEqual(fields["doi"], "10.1109/map.55")
        self.assertEqual(fields["authors"], "Sam North; Rae South")

    def test_mismatched_or_broken_identifiers_require_review(self):
        self.journal_header()
        self.doc.set_metadata({"subject": "IEEE Journal of Examples;2023;24;7;10.1109/JEX.2023.458"})
        self.first.insert_text((50, 705), "Digital Object Identifier 10.1109/JEX.2023.459", fontsize=8)
        result = extract_ieee_front(self.doc)
        self.assertTrue(result["doi_uncertain"])
        self.assertNotIn("doi", result)
        self.doc.set_metadata({"subject": "IEEE Journal of Examples;2023;24;7;10.1109/JEX-"})
        self.assertNotIn("doi", extract_ieee_front(self.doc))

    def test_page_header_doi_conflicts_with_subject(self):
        self.journal_header()
        self.doc.set_metadata({"subject": "IEEE Journal of Examples;2023;24;7;10.1109/JEX.2023.458"})
        self.first.insert_text((50, 50), "DOI: 10.1109/JEX.2023.460", fontsize=8)
        result = extract_ieee_front(self.doc)
        self.assertTrue(result["doi_uncertain"])
        self.assertNotIn("doi", result)

    def test_reference_identifiers_are_not_used(self):
        self.journal_header()
        self.first.insert_text((60, 300), "DOI: 10.1109/data.865", fontsize=9)
        self.first.insert_text((60, 500), "VI. REFERENCES", fontsize=9)
        self.first.insert_text((60, 600), "Digital Object Identifier 10.1109/cited.781", fontsize=9)
        fields = extract_ieee_front(self.doc)
        self.assertNotIn("doi", fields)
        self.assertNotIn("pages", fields)

    def test_arbitrary_subject_or_body_references_do_not_activate_parser(self):
        self.doc.set_metadata({"subject": "A note on IEEE events;2021;16;7;10.9999/name.4312"})
        self.first.insert_text((80, 85), "Proceedings of an imaginary society")
        self.first.insert_text((80, 195), "See IEEE Journal of Examples, Vol. 24, No. 1, 2021")
        self.first.insert_text((80, 210), "2021 Map Conference | ISBN 000 IEEE | DOI: 10.1109/MAP.55")
        self.assertEqual(extract_ieee_front(self.doc), {})

    def test_continuous_volume_and_first_author_attribute(self):
        self.doc.set_metadata({"title": "Seasonal Mapping of Arctic", "author": "Rae North"})
        self.first.insert_text((70, 34), "IEEE TRANSACTIONS ON EXAMPLES, VOL. 15, 2023", fontsize=8)
        self.first.insert_text((100, 97), "Seasonal Mapping of Arctic", fontsize=20)
        self.first.insert_text((83, 122), "Vegetation in Coastal Regions", fontsize=20)
        self.first.insert_text((52, 157), "Rae North, Member, IEEE, Lee West, and Pat Ray, Fellow, IEEE", fontsize=11)
        self.first.insert_text((72, 200), "Abstract: Contributions", fontsize=10)
        fields = extract_ieee_front(self.doc)
        self.assertEqual(fields["title"], "Seasonal Mapping of Arctic Vegetation in Coastal Regions")
        self.assertEqual(fields["authors"], "Rae North; Lee West; Pat Ray")
        self.assertEqual((fields["volume"], fields["year"]), ("15", 2023))
        self.assertNotIn("issue", fields)

    def test_early_access_without_volume_ignores_copyright_and_doi_year(self):
        self.first.insert_text((160, 32), "IEEE TRANSACTIONS ON URBAN DESIGN", fontsize=8)
        self.first.insert_text((120, 93), "Seasonal Variation in Urban Design", fontsize=20)
        self.first.insert_text((98, 136), "Sam West (Member, IEEE),", fontsize=11)
        self.first.insert_text((98, 154), "and Lee North, Graduate Student Member, IEEE", fontsize=11)
        self.first.insert_text((35, 670), "Digital Object Identifier 10.1109/DEMO.2023.87654", fontsize=8)
        self.first.insert_text((35, 743), "Copyright 2024 IEEE", fontsize=8)
        fields = extract_ieee_front(self.doc)
        self.assertEqual(fields["venue"], "IEEE TRANSACTIONS ON URBAN DESIGN")
        self.assertEqual(fields["authors"], "Sam West; Lee North")
        self.assertNotIn("year", fields)
        self.first.insert_text((35, 691), "Date of publication April 3, 2025; date of current version", fontsize=8)
        self.assertEqual(extract_ieee_front(self.doc)["year"], 2025)

    def test_accepted_manuscript_publisher_notice(self):
        self.first.insert_text((21, 22), "This article has been accepted for publication in IEEE Transactions on", fontsize=8)
        self.first.insert_text((21, 34), "Urban Planning. This is the author's version and is subject to change.", fontsize=8)
        self.first.insert_text((21, 44), "Citation information: DOI 10.1109/DEMO.2021.012", fontsize=8)
        self.first.insert_text((61, 104), "Mapping the City of Tomorrow", fontsize=16)
        self.first.insert_text((61, 126), "Dana Hill, Senior Member, IEEE, and Mia May", fontsize=11)
        self.first.insert_text((61, 148), "Abstract: Data", fontsize=10)
        self.first.insert_text((61, 200), "Citation information: DOI 10.1109/OTHER.2020.45", fontsize=10)
        self.assertEqual(extract_ieee_front(self.doc), {
            "title": "Mapping the City of Tomorrow", "venue": "IEEE Transactions on Urban Planning",
            "authors": "Dana Hill; Mia May", "doi": "10.1109/demo.2021.012",
        })

    def test_older_accepted_manuscript_notice_has_title_after_identifier(self):
        self.first.insert_text((50, 27), "This article has been accepted for publication in a future issue.", fontsize=7)
        self.first.insert_text((50, 36), "Citation information: DOI 10.1109/DEMO.2024.09, IEEE", fontsize=7)
        self.first.insert_text((50, 45), "Weather Journal", fontsize=7)
        self.first.insert_text((60, 115), "Mapping Historical Weather Patterns", fontsize=19)
        fields = extract_ieee_front(self.doc)
        self.assertEqual(fields["venue"], "IEEE Weather Journal")
        self.assertEqual(fields["doi"], "10.1109/demo.2024.09")
        self.assertNotIn("year", fields)

    def test_membership_only_without_imprint_preserves_author_order(self):
        self.first.insert_text((100, 91), "Forecasting River Levels", fontsize=18)
        self.first.insert_text((100, 116), "Across Climatic Regions", fontsize=18)
        self.first.insert_text((50, 159), "Kim Lake*, Student Member, IEEE, Sam Hale,", fontsize=11)
        self.first.insert_text((50, 176), "and Ann Roe, Life Fellow, IEEE", fontsize=11)
        self.first.insert_text((50, 212), "Abstract: Sample", fontsize=10)
        self.assertEqual(extract_ieee_front(self.doc), {
            "title": "Forecasting River Levels Across Climatic Regions",
            "authors": "Kim Lake; Sam Hale; Ann Roe",
        })

    def test_body_mentions_do_not_activate_early_access(self):
        self.first.insert_text((63, 74), "Putting Samples in Context", fontsize=18)
        self.first.insert_text((63, 105), "Dana Hill and Lee Ray", fontsize=11)
        self.first.insert_text((63, 130), "Abstract", fontsize=10)
        self.first.insert_text((63, 156), "Rae West, Member, IEEE", fontsize=11)
        self.first.insert_text((63, 182), "IEEE Transactions on Examples", fontsize=8)
        self.assertEqual(extract_ieee_front(self.doc), {})
