#!/usr/bin/env python
# -*- coding: utf-8 -*-

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from ui.topbar import TopBar


class AccountPublicationDaysTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def test_account_publication_days(self):
        topbar = TopBar()
        topbar.type_combo.setCurrentText("账号图文")
        self.assertEqual(topbar.get_published_within_days(), 30)
        for days, expected in ((0, 1), (151, 151), (5000, 5000), (5001, 5000)):
            with self.subTest(days=days):
                topbar.days_spin.setValue(days)
                self.assertEqual(topbar.get_published_within_days(), expected)

if __name__ == "__main__":
    unittest.main()
