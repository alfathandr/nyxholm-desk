/** Dipisah dari klien API, karena komponen chat juga dipakai halaman tamu. */
export const HERMES_MAX_IMAGES = 4;
export const HERMES_MAX_IMAGE_BYTES = 4 * 1024 * 1024;

export async function readImageFilesAsDataUrls(
  files: FileList | File[],
  existingCount: number,
): Promise<{ added: string[]; error?: string }> {
  const arr = Array.from(files);
  const added: string[] = [];
  let error: string | undefined;
  for (const file of arr) {
    if (existingCount + added.length >= HERMES_MAX_IMAGES) {
      error = `Maksimal ${HERMES_MAX_IMAGES} gambar per pesan.`;
      break;
    }
    if (!file.type.startsWith("image/")) {
      error = "Hanya berkas gambar yang didukung.";
      continue;
    }
    if (file.size > HERMES_MAX_IMAGE_BYTES) {
      error = "Ukuran gambar maksimal 4 MB.";
      continue;
    }
    const url = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result ?? ""));
      reader.onerror = () => reject(new Error("Gagal membaca gambar."));
      reader.readAsDataURL(file);
    });
    if (url.startsWith("data:image/")) added.push(url);
  }
  return error ? { added, error } : { added };
}
