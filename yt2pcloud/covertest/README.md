# Test sounds for `pcloud covertest`

Seven copies of one three-second tone with one picture, each saved the way one kind of download carries its
cover. `pcloud covertest` uploads them to a folder of their own in pCloud, reads which of them pCloud has a
small picture for, and removes them again. The list of what each file is stands in `../pcloud.py`
(`COVER_TESTS`).

Do not edit them by hand: `../tests/make_covertest_sounds.py` makes them, and the tests check them.
