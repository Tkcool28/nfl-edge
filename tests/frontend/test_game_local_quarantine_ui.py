"""Installed clients must receive the nullable kickoff renderer."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_quarantine_renderer_has_fresh_shell_identity():
    sw = (ROOT / "frontend/sw.js").read_text()
    assert "CACHE_NAME='nfl-edge-shell-v23'" in sw
    assert "SHELL_REVISION='game-local-input-quarantine-v1'" in sw
    assert "nfl-edge-shell-v22" not in sw
    assert "'./app.js'" in sw
    assert "fetch(request,{cache:'no-store'})" in sw


def test_real_game_renderer_shows_unknown_kickoff_and_quarantine():
    source = (ROOT / "frontend/app.js").read_text()
    render = next(line for line in source.splitlines() if line.startswith("function renderGames()"))
    script = """
const host={innerHTML:'',querySelectorAll:()=>[]};
const $=()=>host,esc=String,teamMark=()=>'',boardQb=()=>'',gameRoof=()=>'',wireImages=()=>{};
const state={games:[{game_id:'fixture',away_team:'SF',home_team:'LAR',kickoff_at_utc:null,
 game_status:'KICKOFF_UNCERTAIN',warnings:['INPUT_QUARANTINED:KICKOFF_UNCERTAIN']}]};
""" + render + """
renderGames();
if(!host.innerHTML.includes('Kickoff unconfirmed')||!host.innerHTML.includes('KICKOFF_UNCERTAIN'))
 throw new Error(host.innerHTML);
if(host.innerHTML.includes('1970')) throw new Error('invented epoch kickoff');
"""
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, cwd=ROOT)
