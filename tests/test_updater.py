import unittest

from web.updater import _build_changelog, release_note_bullets


class ReleaseNoteTests(unittest.TestCase):
    def test_version_prefixed_notes_keep_all_bullets(self):
        release = {
            "tag_name": "v1.18.0",
            "body": "v1.18.0\n\n- Find receipts faster.\n- Keep your place in Matching.",
        }

        entry, = _build_changelog([release], "1.17.4")

        self.assertEqual(
            release_note_bullets(entry["description"]),
            ["Find receipts faster.", "Keep your place in Matching."],
        )

    def test_legacy_notes_omit_redundant_title_and_commit_trailers(self):
        notes = (
            "Release v1.17.4: keep your place in Matching\n\n"
            "Keep the table in place while reviewing receipts.\n\n"
            "Find receipts with a searchable picker.\n\n"
            "Co-authored-by: Test Author <author@example.test>\n"
            "Signed-off-by: Test Author <author@example.test>"
        )

        self.assertEqual(
            release_note_bullets(notes),
            ["Keep the table in place while reviewing receipts.", "Find receipts with a searchable picker."],
        )

    def test_legacy_title_only_retains_the_summary(self):
        self.assertEqual(
            release_note_bullets("Release v1.17.4: search receipts"),
            ["search receipts"],
        )
