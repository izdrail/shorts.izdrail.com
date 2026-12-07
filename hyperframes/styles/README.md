# Per-style template overrides

Each video style (see styles/registry.json) may override any shared HyperFrames
template or component by placing a file with the same name here:

    hyperframes/styles/<style-id>/templates/scene_title.html.j2
    hyperframes/styles/<style-id>/components/base.css.j2

Files not present fall back to the shared hyperframes/templates and
hyperframes/components, so a style only carries what makes it distinct and the
reference style stays byte-identical. Override only what the style's identity
needs; shared animation and typography utilities stay in the shared components.
