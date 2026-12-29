import unittest

import _path  # noqa: F401

import kindex_tools


class ReadToolsTest(unittest.TestCase):
    def test_the_offered_tools(self):
        # Spelled out, so a tool is added to the reviewers' set on purpose.
        self.assertEqual(kindex_tools.READ_TOOLS,
                         {"ask", "changelog", "list_nodes", "search", "show"})


if __name__ == "__main__":
    unittest.main()
