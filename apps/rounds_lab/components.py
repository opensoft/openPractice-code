"""Shared HTML for fixed fixture labels and calculated values only."""


def button(label, action, kind="primary"):
    icon = '<span aria-hidden="true">→</span>' if kind == "tile" else ""
    return f'<button name="action" value="{action}" class="{kind}">{label}{icon}</button>'


def toolbar(content):
    return f'<section class="controls">{content}</section>'


def grid(content):
    return f'<div class="grid">{content}</div>'


def title(eyebrow, heading, intro):
    return f'<div class="eyebrow">{eyebrow}</div><h1>{heading}</h1><p>{intro}</p>'


def metric(label, value):
    return f'<div class="metric"><small>{label}</small><strong>{value}</strong></div>'


def line(name, value):
    return f'<div class="line"><span>{name}</span><b>{value}</b></div>'


def panel(heading, content):
    return f"<section><h2>{heading}</h2>{content}</section>"
