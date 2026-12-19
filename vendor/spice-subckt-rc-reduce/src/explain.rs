use crate::Reduction;
use std::fmt::Write;

pub(super) fn render(input: &str, name: &str, reduction: &Reduction) -> String {
    let mut report = String::from("{\"input\":");
    push_string(&mut report, input);
    report.push_str(",\"subcircuit\":");
    push_string(&mut report, name);
    write!(
        report,
        ",\"nodes_before\":{},\"nodes_after\":{},\"elements_before\":{},\"elements_after\":{}",
        reduction.nodes_before,
        reduction.nodes_after,
        reduction.elements_before,
        reduction.elements_after
    )
    .expect("writing to a String");
    report.push_str(",\"auto_ports\":[");
    for (index, port) in reduction.auto_ports.iter().enumerate() {
        if index > 0 {
            report.push(',');
        }
        push_string(&mut report, port);
    }
    report.push_str("],\"retained_nodes\":[");
    for (index, (node, reason)) in reduction.retained.iter().enumerate() {
        if index > 0 {
            report.push(',');
        }
        report.push_str("{\"node\":");
        push_string(&mut report, node);
        report.push_str(",\"reason\":");
        push_string(&mut report, reason);
        report.push('}');
    }
    report.push_str("],\"merged_groups\":[");
    for (index, group) in reduction.merged_groups.iter().enumerate() {
        if index > 0 {
            report.push(',');
        }
        report.push_str("{\"survivor\":");
        push_string(&mut report, &group.survivor);
        report.push_str(",\"members\":[");
        for (index, member) in group.members.iter().enumerate() {
            if index > 0 {
                report.push(',');
            }
            push_string(&mut report, member);
        }
        report.push_str("]}");
    }
    report.push_str("],\"merged_devices\":[");
    for (index, merge) in reduction.merged_devices.iter().enumerate() {
        if index > 0 {
            report.push(',');
        }
        report.push_str("{\"survivor\":");
        push_string(&mut report, &merge.survivor);
        report.push_str(",\"members\":[");
        for (index, member) in merge.members.iter().enumerate() {
            if index > 0 {
                report.push(',');
            }
            push_string(&mut report, member);
        }
        report.push_str("],\"m\":");
        push_string(&mut report, &merge.m);
        report.push('}');
    }
    report.push_str("],\"body_ties\":[");
    for (index, tie) in reduction.body_ties.iter().enumerate() {
        if index > 0 {
            report.push(',');
        }
        report.push_str("{\"device\":");
        push_string(&mut report, &tie.device);
        report.push_str(",\"body\":");
        push_string(&mut report, &tie.body);
        report.push_str(",\"status\":");
        push_string(&mut report, tie.status);
        report.push_str(",\"rail\":");
        if let Some(rail) = &tie.rail {
            push_string(&mut report, rail);
        } else {
            report.push_str("null");
        }
        report.push('}');
    }
    report.push_str("]}");
    report
}

fn push_string(out: &mut String, value: &str) {
    out.push('"');
    for character in value.chars() {
        match character {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{0000}'..='\u{001f}' => {
                write!(out, "\\u{:04x}", u32::from(character)).expect("writing to a String");
            }
            _ => out.push(character),
        }
    }
    out.push('"');
}
