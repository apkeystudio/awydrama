## list category
curl -X GET "https://www.klipx.web.id/api/drama/category" \
  -H "x-api-key: kx_drama_396be4ea44a0847465231e0ebae266135b1c90637705ee2c"

  response:
  {
  "success": true,
  "total": 3,
  "data": [
    {
      "id": 2,
      "uuid": "3c5b3f3d-f1a9-4b5c-96c7-a52d7988de22",
      "name": "18+",
      "slug": "18",
      "is_menu": 1,
      "drama_count": 4
    },
    {
      "id": 3,
      "uuid": "1ecddd55-b9d9-41d5-9428-67500afe4bd0",
      "name": "Revenge",
      "slug": "revenge",
      "is_menu": 0,
      "drama_count": 1
    }
  ]
}

## category
curl -X POST "https://www.klipx.web.id/api/drama/category" \
  -H "Content-Type: application/json" \
  -H "x-api-key: kx_drama_396be4ea44a0847465231e0ebae266135b1c90637705ee2c" \
  -d '{
    "name": "CEO & Romance",
    "slug": "ceo-romance",
    "is_menu": 0
  }'


## drama
curl -X POST "https://www.klipx.web.id/api/drama/" \
  -H "Content-Type: application/json" \
  -H "x-api-key: kx_drama_396be4ea44a0847465231e0ebae266135b1c90637705ee2c" \
  -d '{
    "title": "Revenge of the Billionaire Heiress",
    "seo_title": "Revenge of the Billionaire Heiress - Short Drama",
    "desc": "After being betrayed, she returns stronger to reclaim everything.",
    "cover_url": "https://example.com/covers/heiress.jpg",
    "category_slugs": ["ceo-romance"],
    "total_view": 0
  }'

  ## episode
  curl -X POST "https://www.klipx.web.id/api/drama/episode" \
  -H "Content-Type: application/json" \
  -H "x-api-key: kx_drama_396be4ea44a0847465231e0ebae266135b1c90637705ee2c" \
  -d '{
    "uuid_short_drama": "PASTE_UUID_DRAMA_DI_SINI",
    "episode": 1,
    "type": "mp4",
    "url": "https://example.com/videos/ep-1.mp4"
  }'


  Body Parameters (JSON)
Field	Tipe	Wajib	Keterangan
uuid_short_drama	string	Ya	UUID drama tujuan
url	string	Ya	URL file video (MP4 atau HLS M3U8)
episode	number	Opsional	Nomor urut episode (otomatis last + 1 jika dikosongkan)
type	"mp4" | "m3u8"	Opsional	Format stream (default "mp4")
slug	string	Opsional	Otomatis dibuat unik jika dikosongkan