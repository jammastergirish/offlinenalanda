# OfflineNalanda · नालन्दा

A library that lives on your Mac and keeps working without the internet.

Nalanda was the great university and library of ancient India. OfflineNalanda puts a small
version of that on your own computer: an encyclopedia, books, maps, lessons, a private AI chat,
and your own email, files and posts, all searchable, all offline.

![The OfflineNalanda home page, showing the Library, Chat and Maps](docs/screenshots/home.png)

## What's inside

### Wikipedia and other books

Full English Wikipedia with pictures (about 127 GB), or smaller versions, plus any book from
[Kiwix](https://kiwix.org)'s catalog: WikiMed, iFixit repair guides, Wiktionary, Project Gutenberg,
Stack Exchange sites, survival and water-treatment guides, Hindi Wikipedia and more. Each one
updates itself when a newer version comes out.

![A Wikipedia article about the bowline knot, shown offline in OfflineNalanda's style](docs/screenshots/wikipedia.jpg)

![The Add books page, with suggested books and their sizes](docs/screenshots/books.png)

### Maps

OpenStreetMap for the whole world, with street-level detail for the areas you choose. Search for
towns, streets, shops, parks and kinds of places ("cafe", "hospital"), like a map app. It can't
find house-number addresses or give directions.

![The offline map of San Francisco, with search results for cafes](docs/screenshots/maps.jpg)

### Chat

Talk to the AI models you already run in [Ollama](https://ollama.com). Chat can look up your
offline Wikipedia and cite the articles it used. Conversations are saved on your Mac.

![A chat answering "Why is the sky blue?" with citations from offline Wikipedia](docs/screenshots/chat.png)

### Your archives

Browse and search your Gmail and Google Drive (from [Google Takeout](https://takeout.google.com))
and your X (Twitter) archive. Your files stay where they are; OfflineNalanda only builds a search index.

![Gmail from Google Takeout: labels, conversations and an open email thread](docs/screenshots/mail.png)

<table>
  <tr>
    <td><img src="docs/screenshots/drive.png" alt="Google Drive from Takeout: a folder, with a Word document's text shown"></td>
    <td><img src="docs/screenshots/x.png" alt="An X archive: posts with photos and links"></td>
  </tr>
</table>

The screenshots use made-up demo data.

### Lessons

Optional [Kolibri](https://learningequality.org/kolibri/): Khan Academy videos and exercises, for
children and students.

## Install

You need a Mac (Apple Silicon or Intel) and enough free disk space for what you choose. The
setup screen shows the size of everything before it downloads.

```bash
curl -LsSf https://raw.githubusercontent.com/jammastergirish/offlinenalanda/main/install.sh | sh
```

This installs [uv](https://docs.astral.sh/uv/) if you don't have it, copies OfflineNalanda into
`~/OfflineNalanda/app`, adds the `offlinenalanda` command, and opens the setup screen in your browser.
Nothing large downloads until you press **Start**.

![The setup screen: choose a Wikipedia version and see the size before anything downloads](docs/screenshots/settings.png)

For Chat, install [Ollama](https://ollama.com) and pull a model, for example `ollama pull gemma3`.

## Use

```bash
offlinenalanda          # start it and open it in your browser
offlinenalanda stop     # quit it
offlinenalanda status   # what's installed and running
```

It opens at http://127.0.0.1:8700. OfflineNalanda runs only when you start it. If you'd like it to
start when you log in, turn that on in **Settings**.

## Privacy

- Everything runs on your Mac and only answers requests from your Mac. Other computers on your
  network can't reach it.
- It goes online only to download and update what you chose: Kiwix books, map data, Kolibri and
  its courses, and the tools it needs. It sends no usage data, and it switches off Kolibri's.
- Emails open with scripts and internet images blocked, so tracking pixels can't report that you read them.
- Your archives are read where they are, never uploaded, changed or copied.

## Where things are

Everything lives in `~/OfflineNalanda`: downloaded books in `library/`, maps in `maps/`, saved chats in
`chats/`, archive search indexes in `archives/`, logs in `logs/`, and your choices in `config.json`.

To uninstall, quit OfflineNalanda, then delete `~/OfflineNalanda` and `~/.local/bin/offlinenalanda`.
If you turned on "start when I log in", also delete
`~/Library/LaunchAgents/com.offlinenalanda.app.plist`.

## Built on

[Kiwix](https://kiwix.org) and its `kiwix-serve` · [OpenStreetMap](https://www.openstreetmap.org/copyright)
data (© OpenStreetMap contributors, ODbL) · [Protomaps](https://protomaps.com) map builds, style and
`pmtiles` · [MapLibre GL JS](https://maplibre.org) · [Kolibri](https://learningequality.org/kolibri/) ·
[Ollama](https://ollama.com) · [pypdf](https://pypdf.readthedocs.io) · [uv](https://docs.astral.sh/uv/).
OfflineNalanda downloads these tools from their official sources and checks each download against
its published checksum.

## License

MIT. See [LICENSE](LICENSE).
