import assert from "node:assert/strict";
import { test } from "node:test";
import { Group, Mesh, type Object3D } from "three";
import { namedPart } from "../src/viewer/SceneViewer";

test("3D picking keeps the exact Blender node name and skips container and primitive names", () => {
  const root = new Group();
  root.name = "Scene";
  const container = new Group();
  container.name = "RootNode";
  const assembly = new Group();
  assembly.name = "Assembly";
  const mesh = new Mesh();
  mesh.name = "server_03";
  root.add(container);
  container.add(assembly);
  assembly.add(mesh);
  assert.deepEqual(namedPart(mesh, root), { name: "server_03", object: mesh });

  const names = new WeakMap<Object3D, string | null>([[mesh, "server.03 A"], [assembly, "Assembly"], [container, "AuxScene"]]);
  assert.deepEqual(namedPart(mesh, root, names), { name: "server.03 A", object: mesh });
  names.delete(mesh);
  assert.deepEqual(namedPart(mesh, root, names), { name: "Assembly", object: assembly });
  names.delete(assembly);
  assert.equal(namedPart(mesh, root, names), null);
});
