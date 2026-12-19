def test_mem_db_isolated(mem_db):
    mem_db.x.insert_one({"a": 1})
    assert mem_db.x.count_documents({}) == 1


def test_contract_imports():
    from resultpipe import config, grades, models  # noqa: F401
    from resultpipe.colleges import ADAPTERS

    assert set(ADAPTERS) == {"nsut", "dtu", "igdtuw"}
    assert grades.grade_points("igdtuw", "a+") == 10
    assert grades.normalize_grade("0") == "O"
