"""The suite's `-n auto` worker count: one per physical core it may run on"""

from conftest import physical_cores


def _fake_sysfs(root, siblings):
    """`siblings`: logical CPU -> its core's thread_siblings_list text."""
    for cpu, text in siblings.items():
        topology = root / f"cpu{cpu}" / "topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(text + "\n")
    return root


def test_smt_siblings_count_as_one_core(tmp_path):
    # Two cores with two threads each, numbered the way Linux pairs them.
    sysfs = _fake_sysfs(tmp_path, {0: "0,2", 1: "1,3", 2: "0,2", 3: "1,3"})
    assert physical_cores([0, 1, 2, 3], sysfs) == 2


def test_only_the_cpus_this_process_may_use_count(tmp_path):
    # An LSF slot or taskset pinned to one thread of each of two cores.
    sysfs = _fake_sysfs(tmp_path, {0: "0,2", 1: "1,3", 2: "0,2", 3: "1,3"})
    assert physical_cores([0, 1], sysfs) == 2
    assert physical_cores([0, 2], sysfs) == 1


def test_a_cpu_without_topology_counts_alone(tmp_path):
    sysfs = _fake_sysfs(tmp_path, {0: "0,1", 1: "0,1"})
    assert physical_cores([0, 1, 5], sysfs) == 2
    assert physical_cores([], sysfs) == 1
