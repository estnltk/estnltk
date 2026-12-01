"""`RelationArcVisualiser`: EstNLTK relation layers as SVG arc diagrams."""

from collections.abc import Callable, Iterable, Sequence
from typing import Any

from estnltk import Span
from estnltk_core import RelationLayer
from estnltk_core.layer.relation_layer import Relation
from IPython.display import display_html

from estnltk.visualisation.arc_visualiser.extract import RowSpec
from estnltk.visualisation.arc_visualiser.relation_extract import (
    AnnotationSpec,
    EdgeSpec,
    RelationConfig,
    extract_relations,
    target_name,
)
from estnltk.visualisation.arc_visualiser.relation_model import relation_window
from estnltk.visualisation.arc_visualiser.relation_svg import render_relation_svg
from estnltk.visualisation.arc_visualiser.style import Style
from estnltk.visualisation.arc_visualiser.svg import html_blocks

Relations = Relation | Iterable[Relation] | None
Highlight = Relation | Span | Iterable[Relation | Span] | None


class RelationArcVisualiser:
    """Draws the relations of a `RelationLayer` as arcs between span boxes.

    Each relation becomes edges between its named spans. By default this is a
    star from the relation's first filled span (in the layer's `span_names`
    order) to each other filled span, so a two-span layer (`mention`, `entity`)
    gets one arc per relation and a PropBank-style layer (`verb`, `arg0`, ...)
    gets arcs from the verb to its arguments. Sentences linked by relations are
    drawn in one diagram, with "…" for the sentences between them.

    This is one way to show a relation layer. A `RelationLayer` does not define
    relations as directed links between its spans; the arc direction only comes
    from the `span_names` order (or `hub`/`edges`)::

        vis = RelationArcVisualiser(label="rel_type", annotations=[("ner", "nertag")])
        vis(text["temporal_relations"])          # display in a notebook
        vis(layer, highlight=layer[0], window=2) # one relation, 2 words around
        vis(layer, highlight=text.ner[0])        # emphasise a named entity
        svg = vis.svg(layer, relation=layer[0])

    Parameters
    ----------
    hub
        Span name of the centre of each relation's star (e.g. `"verb"`);
        relations without that span fall back to their first filled span.
    edges
        Function `relation -> [(source, target), ...]` or `(source, target,
        label)` triples of span names, replacing the star (e.g. for chains).
        Pairs with an unfilled span are skipped.
    label
        Edge label: the target span's name (default), the name of a relation
        attribute (distinct values of ambiguous relations joined with `|`), a
        function `(relation, source, target) -> str`, or `None` for no labels.
    span_names
        Show the span names in the labels under the span boxes.
    hub_label
        A relation attribute (e.g. `"sense_id"`) shown under the hub span.
    attach
        Where arcs attach to multi-word spans: `"centre"` of the span or the
        span's syntactic `"head"` word (needs `syntax_layer`).
    words_layer
        Layer whose spans are the words (columns) of the diagram.
    sentence_layer
        Layer of sentences; without it, the whole text is one diagram.
    syntax_layer
        Layer with the attributes `id` and `head`, used by `attach="head"`.
    rows, ambiguous, missing
        Rows drawn under the words, as in `DependencyTreeVisualiser`; functions
        get the word's span of `words_layer`. `ambiguous` applies only to rows.
    annotations
        Span layers drawn as tracks of boxes under the rows and span nodes, each
        given as a layer name (unlabelled boxes) or `(layer, attribute)` (the
        attribute's value inside each box, all distinct values of ambiguous
        spans joined with `|`). A box covers the words its span overlaps;
        overlapping spans of one layer are stacked. Use these for multi-word
        layers such as `ner`, which give no values as `rows`. Unlike the
        `overlay_layer` of `DependencyTreeVisualiser` (one layer, boxes behind
        the words), the boxes are kept apart from the span boxes of relations.
    style
        Colours and sizes, see `Style`.
    render_svg_as_img
        In `html_output()` and notebook display, put each SVG in an `<img>` as a
        base64 data URI instead of inline `<svg>`. Use it for notebooks whose
        saved outputs should show the diagrams when opened without re-running
        (Jupyter strips inline SVG from untrusted outputs). Off by default:
        GitHub's notebook viewer blocks such data URIs and shows a broken image
        instead (it shows inline SVG), text in an `<img>` cannot be selected or
        searched, and page CSS cannot style it. `svg()` and `svgs()` always
        return plain SVG.
    """

    def __init__(
        self,
        hub: str | None = None,
        edges: Callable[[Relation], Iterable[EdgeSpec]] | None = None,
        label: str | Callable[[Relation, str, str], Any] | None = target_name,
        span_names: bool = False,
        hub_label: str | None = None,
        attach: str = "centre",
        words_layer: str = "words",
        sentence_layer: str = "sentences",
        syntax_layer: str | None = None,
        rows: Sequence[RowSpec] = (),
        annotations: Sequence[AnnotationSpec] = (),
        ambiguous: str = "first",
        missing: str = "-",
        style: Style | None = None,
        render_svg_as_img: bool = False,
    ):
        if ambiguous not in ("first", "all"):
            raise ValueError(f"ambiguous must be 'first' or 'all', got {ambiguous!r}")
        if attach not in ("centre", "head"):
            raise ValueError(f"attach must be 'centre' or 'head', got {attach!r}")
        if attach == "head" and syntax_layer is None:
            raise ValueError("attach='head' needs a syntax_layer")
        self.config = RelationConfig(
            hub=hub,
            edges=edges,
            label=label,
            span_names=span_names,
            hub_label=hub_label,
            attach=attach,
            words_layer=words_layer,
            sentence_layer=sentence_layer,
            syntax_layer=syntax_layer,
            rows=tuple(rows),
            annotations=tuple(annotations),
            ambiguous=ambiguous,
            missing=missing,
        )
        self.style = style or Style()
        self.render_svg_as_img = render_svg_as_img

    def svgs(
        self,
        layer: RelationLayer,
        sentence: int | None = None,
        relation: Relations = None,
        highlight: Highlight = None,
        window: int | None = None,
    ) -> list[str]:
        """SVG strings of all sentence groups, or of those selected (the
        arguments are described in `__call__`)."""
        svgs = []
        for _, model in extract_relations(
            layer, self.config, sentence, relation, highlight
        ):
            if window is not None:
                model = relation_window(model, window)
            svgs.append(render_relation_svg(model, self.style))
        return svgs

    def svg(
        self,
        layer: RelationLayer,
        sentence: int | None = None,
        relation: Relations = None,
        highlight: Highlight = None,
        window: int | None = None,
    ) -> str:
        """SVG string of one diagram (the arguments are described in `__call__`).

        Raises `ValueError` when the selection gives more than one diagram.
        """
        svgs = self.svgs(layer, sentence, relation, highlight, window)
        if len(svgs) != 1:
            raise ValueError(
                f"the selection gives {len(svgs)} diagrams; give `sentence`, "
                f"`relation` or `highlight`, or use `svgs`"
            )
        return svgs[0]

    def html_output(
        self,
        layer: RelationLayer,
        sentence: int | None = None,
        relation: Relations = None,
        highlight: Highlight = None,
        window: int | None = None,
    ) -> str:
        """HTML with the diagrams (the arguments are described in `__call__`).

        Each diagram is in its own horizontally scrollable `div`; wide diagrams
        scroll instead of being scaled down to the notebook cell width.
        """
        return html_blocks(
            self.svgs(layer, sentence, relation, highlight, window),
            as_img=self.render_svg_as_img,
        )

    def __call__(
        self,
        layer: RelationLayer,
        sentence: int | None = None,
        relation: Relations = None,
        highlight: Highlight = None,
        window: int | None = None,
    ) -> None:
        """Display the diagrams in a notebook.

        Sentences linked by the drawn relations share one diagram (a sentence
        group). Without `sentence` and `highlight` all groups are drawn;
        sentences without relations are left out.

        Parameters
        ----------
        layer
            The `RelationLayer` to draw; its `Text` must have the words and
            sentence layers and the layers used by `rows`, `annotations` and
            `syntax_layer`.
        sentence
            Index of a sentence (negative indices count from the end): draw
            only the group that contains it, or the sentence alone if it has
            no relations.
        relation
            A `Relation` or several: draw only these relations (and the
            sentence groups they link).
        highlight
            Relations and spans of any layer of the `Text` (e.g. `text.ner[0]`,
            a list of spans or a layer slice), also mixed. Emphasises the
            relations, the words of the spans and the annotation boxes of the
            spans. Highlighted relations must be among the drawn ones. Without
            `sentence` only the diagrams that contain the highlight are drawn;
            with `sentence` the highlighted spans must be in its diagram.
        window
            Keep only the highlighted words (or, without a highlight, the spans
            of all drawn relations) and `window` words on each side of them;
            hidden words become "…". `window=0` draws just those words. `None`
            (default) draws the whole sentences.
        """
        display_html(
            self.html_output(layer, sentence, relation, highlight, window), raw=True
        )
