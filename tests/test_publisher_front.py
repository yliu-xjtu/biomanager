"""纯本地生成的出版社版式片段，不使用实际文章、作者或网络。"""
import unittest

import fitz

from core.publisher_front import extract_publisher_front


class PublisherFrontTests(unittest.TestCase):
    def setUp(self):
        self.doc = fitz.open()
        self.addCleanup(self.doc.close)
        self.page = self.doc.new_page(width=600, height=800)

    def put(self, x, y, text, size=8):
        self.page.insert_text((x, y), text, fontsize=size)

    def journal(self, imprint=True, subject="Journal of Samples, 42 (2023) 765432. doi:10.1016/j.demo.2023.765432"):
        self.doc.set_metadata({"title": "Untitled", "author": "Lee North", "subject": subject})
        if imprint:
            self.put(210, 37, "Journal of Samples 42 (2023) 765432")
        self.put(200, 60, "Contents lists available at ScienceDirect")
        self.put(180, 95, "Journal of Samples", 17)
        self.put(152, 120, "journal homepage: www.elsevier.com/locate/example")
        self.put(38, 165, "Mapping Island Gardens and", 14)
        self.put(38, 184, "Natural Habitats", 14)
        self.put(38, 205, "Lee North*, Morgan West", 10)
        self.put(170, 205, ", Lou O'Brien", 10)
        self.put(38, 220, "Example University", 7)
        self.put(38, 244, "A R T I C L E  I N F O", 9)
        self.put(38, 288, "https://doi.org/10.1016/j.dataset.2021.1111")
        self.put(38, 723, "Received 2021; Accepted 2022; Available online 2022")

    def conference(self):
        self.put(70, 30, "2024 International Symposium on Weather Forecasting")
        self.put(80, 107, "Long-Range Observations of", 21)
        self.put(130, 135, "Ocean Currents", 21)
        self.put(330, 176, "Rae North*", 11)
        self.put(55, 176, "Sam South", 11)
        self.put(60, 189, "University of Example", 10)
        self.put(90, 200, "Example City", 10)
        self.put(207, 225, "Jo Doe", 11)
        self.put(33, 276, "Abstract", 14)
        self.put(45, 372, "DOI: 10.1109/data.2024.111")
        self.put(58, 749, "Copyright 2024 IEEE")
        self.put(58, 759, "DOI 10.1109/DEMO.2024.012")
        self.put(303, 760, "105")

    def test_article_number_and_all_authors_instead_of_sole_metadata_name(self):
        self.journal()
        self.put(38, 700, "https://doi.org/10.1016/j.demo.2023.765432")
        fields = extract_publisher_front(self.doc)
        self.assertEqual(fields, {
            "title": "Mapping Island Gardens and Natural Habitats",
            "authors": "Lee North; Morgan West; Lou O'Brien",
            "year": 2023, "volume": "42", "venue": "Journal of Samples",
            "pages": "765432", "doi": "10.1016/j.demo.2023.765432",
        })
        self.doc.set_metadata({})
        self.assertEqual(extract_publisher_front(self.doc), fields)

    def test_subject_with_issue_and_traditional_pages(self):
        self.journal(False, "Journal of Samples, 42(1) (2023) 83-90. DOI: 10.1016/j.demo.2022.991")
        fields = extract_publisher_front(self.doc)
        self.assertEqual((fields["volume"], fields["issue"], fields["year"], fields["pages"]),
                         ("42", "1", 2023, "83-90"))
        self.assertEqual(fields["doi"], "10.1016/j.demo.2022.991")

    def test_superscript_affiliations_are_not_names(self):
        self.put(120, 41, "Journal of Samples 6 (2022) 301-321")
        self.put(38, 84, "journal homepage: www.elsevier.com/locate/example")
        self.put(38, 104, "Wildlife Observation Techniques", 14)
        self.put(40, 120, "Lee West", 10)
        self.put(84, 116, "a,*", 7)
        self.put(94, 120, ", Mary North", 10)
        self.put(150, 116, "b", 7)
        self.assertEqual(extract_publisher_front(self.doc)["authors"], "Lee West; Mary North")

    def test_conflicting_dois_or_imprints_prevent_linking(self):
        self.journal()
        self.put(40, 700, "https://doi.org/10.1016/j.demo.2023.654321")
        fields = extract_publisher_front(self.doc)
        self.assertTrue(fields["doi_uncertain"])
        self.assertNotIn("doi", fields)
        self.doc.set_metadata({"subject": "Journal of Samples, 30 (2020) 88-95. doi:10.1016/j.demo.2023.654321"})
        self.assertTrue(extract_publisher_front(self.doc)["doi_uncertain"])

    def test_references_cannot_supply_doi(self):
        self.journal(subject="")
        self.put(40, 620, "References", 10)
        self.put(40, 699, "https://doi.org/10.1016/j.demo.2011.11111")
        self.assertNotIn("doi", extract_publisher_front(self.doc))

    def test_conference_columns_copyright_and_verified_folios(self):
        self.conference()
        self.doc.set_metadata({"author": "Sam South (Example University)"})
        self.doc.new_page(width=600, height=800).insert_text((303, 760), "106", fontsize=8)
        fields = extract_publisher_front(self.doc)
        self.assertEqual(fields, {
            "title": "Long-Range Observations of Ocean Currents",
            "authors": "Sam South; Rae North; Jo Doe",
            "venue": "2024 International Symposium on Weather Forecasting",
            "year": 2024, "pages": "105-106", "doi": "10.1109/demo.2024.012",
        })
        self.doc.set_metadata({})
        self.assertEqual(extract_publisher_front(self.doc), fields)

    def test_no_page_range_inferred_from_length_only(self):
        self.conference()
        self.doc.new_page(width=600, height=800).insert_text((303, 760), "205", fontsize=8)
        self.assertNotIn("pages", extract_publisher_front(self.doc))

    def test_conference_footer_must_match_publisher(self):
        self.put(64, 30, "2023 ACM Conference on Examples")
        self.put(62, 97, "A Study of Folktales", 18)
        self.put(70, 128, "Mary North", 10)
        self.put(47, 745, "Copyright ACM")
        self.put(47, 756, "https://doi.org/10.1145/1234567.7654321")
        self.assertEqual(extract_publisher_front(self.doc)["doi"], "10.1145/1234567.7654321")
        self.put(47, 767, "DOI 10.1109/EXAMPLE.2024.012")
        self.assertTrue(extract_publisher_front(self.doc)["doi_uncertain"])

    def test_publication_markers_in_body_do_not_trigger_layout(self):
        self.put(40, 53, "Article on Nature Reserves", 18)
        self.put(33, 255, "2023 International Conference Example")
        self.put(33, 300, "Journal homepage: www.elsevier.com/locate/test")
        self.put(33, 740, "DOI: 10.1109/DEMO.2023.439")
        self.assertEqual(extract_publisher_front(self.doc), {})
