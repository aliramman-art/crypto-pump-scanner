    # Visible pivots and node labels
    visible = [
        p for p in pivots
        if p["i"] >= offset
    ]

    # Identify four consecutive nodes:
    # H1 -> L1 -> H2 -> L2
    # H2 higher than H1
    # L2 lower than L1
    special_nodes = set()

    for j in range(len(pivots) - 3):

        seq = pivots[j:j+4]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "HLHL":
            continue

        h1 = seq[0]["price"]
        l1 = seq[1]["price"]
        h2 = seq[2]["price"]
        l2 = seq[3]["price"]

        if h2 > h1 and l2 < l1:

            for p in seq:
                special_nodes.add(p["node"])

    for p in visible:

        xi = x[p["i"] - offset]

        is_special = (
            p["node"] in special_nodes
        )

        # معمولی: اندازه 8
        # نودهای ویژه: اندازه 24
        node_fontsize = 24 if is_special else 8

        marker_size = 70

        if p["kind"] == "H":

            ax.scatter(
                xi,
                p["price"],
                marker="v",
                s=marker_size,
                color="#ffca28",
                edgecolors="#111827",
                zorder=8
            )

            draw_text(
                ax,
                xi,
                p["price"],
                f"N{p['node']} H",
                color="#ffdf80",
                offset=(0, 19),
                fontsize=node_fontsize,
                box_color="#493b13"
            )

        else:

            ax.scatter(
                xi,
                p["price"],
                marker="^",
                s=marker_size,
                color="#42a5f5",
                edgecolors="#111827",
                zorder=8
            )

            draw_text(
                ax,
                xi,
                p["price"],
                f"N{p['node']} L",
                color="#9bd1ff",
                offset=(0, -20),
                fontsize=node_fontsize,
                box_color="#123654"
            )