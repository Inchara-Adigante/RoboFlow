"""The warehouse grid: parsing, places, movement rules and temporary obstacles."""
from pathlib import Path

import pytest

from roboflow.grid import LayoutError, Warehouse, column_name

SMALL = Path(__file__).resolve().parents[1] / "layouts" / "small.txt"


@pytest.fixture
def wh():
    return Warehouse.from_file(SMALL)


def test_sample_layout_is_parsed(wh):
    assert (wh.height, wh.width) == (10, 20)
    assert len(wh.racks) == 48                       # 6 blocks of 2x2, in 2 bands
    assert wh.packing == {"P1": (9, 9), "P2": (9, 14), "P3": (9, 19)}
    assert wh.chargers == {"CH1": (9, 0), "CH2": (9, 3)}


def test_racks_are_named_like_spreadsheet_cells(wh):
    assert wh.racks["B2"] == (1, 1) and wh.racks["C3"] == (2, 2)
    assert [column_name(i) for i in (0, 25, 26, 27, 51)] == ["A", "Z", "AA", "AB", "AZ"]


def test_robots_pick_from_the_aisle_next_to_a_rack(wh):
    assert sorted(wh.pick_faces("B2")) == [(0, 1), (1, 0)]
    assert wh.locate("b2") == (0, 1)                 # names are case-insensitive
    assert wh.locate("P2") == (9, 14) and wh.locate("CH1") == (9, 0)
    with pytest.raises(KeyError):
        wh.locate("Z99")


def test_racks_and_walls_block_movement(wh):
    assert not wh.is_free((1, 1)) and not wh.is_free((7, 7))       # rack, pillar
    assert not wh.is_free((-1, 0)) and not wh.is_free((0, 20))     # outside
    assert sorted(wh.neighbors((0, 1))) == [(0, 0), (0, 2)]         # the rack below is not a neighbor
    assert len(wh.free_cells()) == 10 * 20 - 48 - 2


def test_temporary_obstacles(wh):
    wh.block((3, 5))
    assert not wh.is_free((3, 5)) and (3, 5) not in set(wh.neighbors((3, 4)))
    wh.unblock((3, 5))
    assert wh.is_free((3, 5))
    with pytest.raises(LayoutError, match="only floor cells"):
        wh.block((1, 1))


def test_render_draws_paths_and_obstacles(wh):
    wh.block((0, 2))
    picture = wh.render([(3, 0), (3, 1), (3, 2)]).splitlines()
    assert picture[0][:4] == "..!." and picture[3][:4] == "S*G."


@pytest.mark.parametrize("layout, message", [
    ("", "empty"),
    ("...\n..", "row 1 has 2 cells"),
    ("..Q\n..P", "unknown cell type"),
    ("...\n...", "at least one packing station"),
    ("P..\nXXX\nX#X", "can never be picked"),
    ("P..............P\n...............#", "clash with station or charger names"),   # rack P2 vs station P2
])
def test_invalid_layouts_are_rejected(layout, message):
    with pytest.raises(LayoutError, match=message):
        Warehouse.from_text(layout)


def test_the_50x50_layouts_match_their_generator():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "scripts" / "make_layout.py"
    spec = importlib.util.spec_from_file_location("make_layout", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name, chargers in (("warehouse_50x50.txt", 10), ("warehouse_50x50_20.txt", 20)):
        wh = Warehouse.from_file(mod.LAYOUTS / name)
        assert wh.rows == mod.build(chargers)
        assert (wh.height, wh.width, len(wh.racks), len(wh.packing), len(wh.chargers)) == (50, 50, 1050, 6, chargers)


def test_rack_names_never_resolve_to_a_charger():
    wh = Warehouse.from_file(Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt")
    assert "C10" in wh.racks and "CH10" in wh.chargers
    assert wh.locate("C10") == wh.pick_face("C10") != wh.chargers["CH10"]
    r, c = wh.racks["C10"]
    assert abs(wh.pick_face("C10")[0] - r) + abs(wh.pick_face("C10")[1] - c) == 1      # right next to the rack
