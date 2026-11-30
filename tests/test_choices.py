from datetime import datetime

import pytest

from ydisk import choices


def test_choices_are_kept_for_later_runs(tmp_path):
    choices.write_choices(tmp_path, {"disk:Фотокамера/a.jpg": "ignore", "disk:Фотокамера/b.jpg": "2005-03-13 12:00:00"})
    assert choices.ignored(tmp_path) == {"disk:Фотокамера/a.jpg"}
    assert choices.given_dates(tmp_path) == {"disk:Фотокамера/b.jpg": datetime(2005, 3, 13, 12)}


def test_no_choices_before_the_first(tmp_path):
    assert choices.read_choices(tmp_path) == {} and choices.given_dates(tmp_path) == {}


def test_a_day_alone_is_shown_at_noon():
    # Like a day in a folder's name: noon stays on that day in any time zone a viewer is in
    assert choices.parse_when("2005-03-13") == datetime(2005, 3, 13, 12)
    assert choices.parse_when("20050313") == datetime(2005, 3, 13, 12)  # Python reads this form too
    assert choices.parse_when("2006-03-21 14:30") == datetime(2006, 3, 21, 14, 30)


@pytest.mark.parametrize("text", ["13.03.2005", "2006-02-30", "2005-03-13 14:30+03:00", "2999-01-01", "",
                                  "0206-02-01", "1899-12-31"])
def test_a_date_it_cannot_take_is_refused(text):
    # A time zone too: the date is as Photos should show it on this Mac. Before 1900, as for dates in
    # names, is a typo; year 1 would also break setting the file's date
    with pytest.raises(ValueError, match="2005-03-13"):
        choices.parse_when(text)


def test_a_damaged_choices_file_is_explained(tmp_path):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/choices.csv").write_text("key,choice\ndisk:Фотокамера/a.jpg,maybe\n", encoding="utf-8")
    with pytest.raises(choices.ChoicesError, match="maybe"):
        choices.read_choices(tmp_path)


def test_a_choices_file_saved_with_a_bom_is_read(tmp_path):
    # As an editor such as TextEdit may save it, after a line was deleted by hand
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/choices.csv").write_text("\ufeffkey,choice\ndisk:Фотокамера/a.jpg,ignore\n", encoding="utf-8")
    assert choices.ignored(tmp_path) == {"disk:Фотокамера/a.jpg"}


@pytest.mark.parametrize("line", ["disk:Фотокамера/a.jpg", ",ignore", "disk:Фотокамера/a.jpg,0001-02-01 12:00:00",
                                  "disk:Фотокамера/a.jpg,ignore,extra"])
def test_a_line_that_is_not_a_choice_is_explained(tmp_path, line):
    # Every command reads the file first, so the advice can only be to fix it there: ignore and date can't run
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/choices.csv").write_text(f"key,choice\n{line}\n", encoding="utf-8")
    with pytest.raises(choices.ChoicesError) as e:
        choices.read_choices(tmp_path)
    assert line in str(e.value) and "delete that line" in str(e.value) and "./ydisk date" not in str(e.value)
