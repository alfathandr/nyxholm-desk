import { readFileSync } from "node:fs";

/** Path aplikasi yang dipakai saat build, dibaca dari hasil build supaya test selalu cocok dengannya. */
export const BASE = (JSON.parse(readFileSync(".next/routes-manifest.json", "utf8")) as { basePath: string }).basePath;
export const at = (path = "") => BASE + path || "/";
/** Pola URL yang berakhir tepat di path ini. */
export const url = (path = "") => new RegExp(`:\\d+${at(path)}$`);
