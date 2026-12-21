"""Headless Blender 4.5.16 + mmd_tools PMX-to-FBX exporter for YousaStage."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def enable_mmd_tools(addon_source: Path | None, addon_libraries: Path | None):
    import addon_utils

    if addon_source:
        sys.path.insert(0, str(addon_source.resolve()))
    if addon_libraries:
        sys.path.insert(0, str(addon_libraries.resolve()))
    module = "mmd_tools" if addon_source else "bl_ext.user_default.mmd_tools"
    addon = addon_utils.enable(module, default_set=False)
    if not addon:
        raise RuntimeError("Failed to enable mmd_tools in headless Blender.")
    from importlib import import_module
    return addon, import_module(module + ".core.pmx")


def sanitize_materials_for_fbx(mesh) -> None:
    """Keep clean Principled BSDF materials referencing base textures only, so Unity FBX import is warning-free."""
    for mat in mesh.data.materials:
        if mat is None:
            continue
        mat.use_nodes = True
        tree = mat.node_tree
        base_img = None
        for node in tree.nodes:
            if node.type == "TEX_IMAGE" and node.image is not None:
                # mmd_tools labels the primary texture node 'mmd_base_tex'
                if node.name == "mmd_base_tex" or base_img is None:
                    base_img = node.image
        tree.nodes.clear()
        shader = tree.nodes.new("ShaderNodeBsdfPrincipled")
        out = tree.nodes.new("ShaderNodeOutputMaterial")
        tree.links.new(shader.outputs["BSDF"], out.inputs["Surface"])
        if base_img is not None:
            img_node = tree.nodes.new("ShaderNodeTexImage")
            img_node.image = base_img
            tree.links.new(img_node.outputs["Color"], shader.inputs["Base Color"])


def main() -> None:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pmx", type=Path, required=True)
    parser.add_argument("--out-fbx", type=Path, required=True)
    parser.add_argument("--out-report", type=Path, required=True)
    parser.add_argument("--addon-source", type=Path)
    parser.add_argument("--addon-libraries", type=Path)
    args = parser.parse_args(argv)
    import bpy

    pmx_path = args.pmx.resolve()
    out_fbx = args.out_fbx.resolve()
    out_report = args.out_report.resolve()
    out_fbx.parent.mkdir(parents=True, exist_ok=True)
    out_report.parent.mkdir(parents=True, exist_ok=True)

    bpy.ops.wm.read_factory_settings(use_empty=True)
    addon, pmx = enable_mmd_tools(args.addon_source, args.addon_libraries)
    model = pmx.load(str(pmx_path))

    bpy.ops.mmd_tools.import_model(
        filepath=str(pmx_path),
        types={"MESH", "ARMATURE", "MORPHS"},
        scale=0.08,
        rename_bones=False,
        clean_model=False,
        remove_doubles=False,
        log_level="WARNING",
    )

    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    armatures = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    if not meshes or not armatures:
        raise RuntimeError(f"Expected mesh + armature after PMX import, got {len(meshes)} meshes, {len(armatures)} armatures.")

    armature = armatures[0]
    mesh = max(meshes, key=lambda o: len(o.data.vertices))

    # Drop internal mmd_tools SDEF helper keys while preserving all PMX vertex morphs.
    if mesh.data.shape_keys:
        for key in list(mesh.data.shape_keys.key_blocks)[1:]:
            if key.name.startswith("mmd_sdef_"):
                mesh.shape_key_remove(key)

    vertex_morphs = [m.name for m in model.morphs if isinstance(m, pmx.VertexMorph)]
    sanitize_materials_for_fbx(mesh)

    bpy.ops.object.select_all(action="DESELECT")
    armature.select_set(True)
    mesh.select_set(True)
    bpy.context.view_layer.objects.active = armature
    bpy.context.view_layer.update()

    bpy.ops.export_scene.fbx(
        filepath=str(out_fbx),
        use_selection=True,
        object_types={"ARMATURE", "MESH"},
        use_mesh_modifiers=False,
        mesh_smooth_type="OFF",
        use_tspace=True,
        apply_unit_scale=True,
        apply_scale_options="FBX_SCALE_ALL",
        add_leaf_bones=False,
        use_armature_deform_only=False,
        bake_anim=False,
        path_mode="RELATIVE",
        embed_textures=False,
        axis_forward="-Z",
        axis_up="Y",
        use_custom_props=False,
    )

    shape_keys = list(mesh.data.shape_keys.key_blocks)[1:] if mesh.data.shape_keys else []
    report = {
        "pmx": str(pmx_path),
        "pmx_sha256": hashlib.sha256(pmx_path.read_bytes()).hexdigest(),
        "blender": bpy.app.version_string,
        "mmd_tools": getattr(addon, "MMD_TOOLS_VERSION", "unknown"),
        "source_vertices": len(model.vertices),
        "source_triangles": len(model.faces) // 3,
        "exported_vertices": len(mesh.data.vertices),
        "exported_triangles": len(mesh.data.polygons),
        "exported_bones": len(armature.data.bones),
        "exported_materials": [m.name for m in mesh.data.materials if m is not None],
        "expected_vertex_morphs": len(vertex_morphs),
        "exported_shape_keys": [k.name for k in shape_keys],
    }
    out_report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[blender_pmx_to_fbx] Exported {out_fbx} ({len(mesh.data.polygons)} tris, {len(shape_keys)} shapes)")


if __name__ == "__main__":
    main()
