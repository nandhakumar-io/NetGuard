"""Unit tests for config search block detection (XML, brace, and indented blocks)."""
from app.api.config_search import _detect_block_range


def test_detect_xml_block_for_open_close_and_inner_lines():
    lines = [
        "<configuration>",
        "  <system>",
        "    <host-name>sw1</host-name>",
        "  </system>",
        "  <snmp>",
        "    <community>",
        "      <name>public</name>",
        "      <authorization>read-only</authorization>",
        "    </community>",
        "  </snmp>",
        "</configuration>",
    ]
    # Matching opening <snmp> (line 5) -> spans lines 5..10
    assert _detect_block_range(lines, 5) == (5, 10)
    # Matching closing </snmp> (line 10) -> spans lines 5..10
    assert _detect_block_range(lines, 10) == (5, 10)
    # Matching inner <name>public</name> (line 7) -> innermost enclosing <community> 6..9
    assert _detect_block_range(lines, 7) == (6, 9)


def test_detect_brace_block_junos_style():
    lines = [
        "system {",
        "    host-name r1;",
        "}",
        "snmp {",
        "    community public {",
        "        authorization read-only;",
        "    }",
        "}",
    ]
    assert _detect_block_range(lines, 4) == (4, 8)
    assert _detect_block_range(lines, 8) == (4, 8)
    assert _detect_block_range(lines, 6) == (5, 7)


def test_detect_indent_block_cisco_style():
    lines = [
        "hostname core-r1",
        "!",
        "interface GigabitEthernet0/1",
        " description Uplink",
        " ip address 10.0.0.1 255.255.255.252",
        "!",
        "line vty 0 4",
        " transport input telnet",
        " login local",
        "!",
    ]
    # Header line (line 3) or indented child (line 5) -> interface block 3..5
    assert _detect_block_range(lines, 3) == (3, 5)
    assert _detect_block_range(lines, 5) == (3, 5)
    # Indented child under line vty (line 8) -> block 7..9
    assert _detect_block_range(lines, 8) == (7, 9)
    # Standalone line 1 -> None
    assert _detect_block_range(lines, 1) is None
