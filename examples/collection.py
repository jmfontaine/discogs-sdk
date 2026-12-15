"""Collection — folders, instances, custom fields, value, and wantlist.

Covers:
  - Folders: list, create, update, delete
  - Browse folder contents (paginated)
  - Add releases to a folder
  - Instance management (rating, move, delete)
  - Custom fields
  - Collection value
  - Wantlist CRUD

All operations need a personal token or OAuth and target a specific user.

By default this example only reads. Set DISCOGS_EXAMPLE_WRITES=1 to also run
the writes, which change the collection and wantlist of that user: each one
says what it changes before it runs, and removes what it added.
"""

import math
import os

from discogs_sdk import Discogs

# The writes below run only when DISCOGS_EXAMPLE_WRITES is "1".
WRITES = os.environ.get("DISCOGS_EXAMPLE_WRITES") == "1"
WRITES_OFF = "Skipping {}: set DISCOGS_EXAMPLE_WRITES=1 to enable the writes."

# Reads DISCOGS_TOKEN, or DISCOGS_CONSUMER_KEY, DISCOGS_CONSUMER_SECRET,
# DISCOGS_ACCESS_TOKEN and DISCOGS_ACCESS_TOKEN_SECRET, from the environment.
# You can also pass them explicitly as constructor arguments.
client = Discogs()

USERNAME = "your_username"
user = client.users.get(USERNAME)

# ━━ Folders ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# List all folders.  Returns a plain list (not paginated).
folders = user.collection.folders.list()
for folder in folders:
    print(f"  [{folder.id}] {folder.name} ({folder.count} items)")

# Folder 0 is the special "All" folder — always present, not editable.
# Folder 1 is "Uncategorized" — the default folder for new additions.

# Get a specific folder.
folder = user.collection.folders.get(1)
print(f"Folder: {folder.name}")

if WRITES:
    print("Writing: creating the folder 'Industrial', renaming it, then deleting it.")
    # Create a new folder.
    new_folder = user.collection.folders.create(name="Industrial")
    try:
        print(f"Created folder #{new_folder.id}: {new_folder.name}")
        # Rename a folder.
        user.collection.folders.update(new_folder.id, name="Industrial / EBM")
    finally:
        # Delete a folder (must be empty), even if the rename failed.
        user.collection.folders.delete(new_folder.id)
else:
    print(WRITES_OFF.format("the folder writes"))


# ━━ Browsing folder contents ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# List releases in a folder (paginated).
# Sort options: "label", "artist", "title", "catno", "format", "rating",
#               "added", "year"
for item in user.collection.folders.get(0).releases.list(
    sort="added",
    sort_order="desc",
):
    info = item.basic_information
    if info:
        artists = ", ".join(a.name or "" for a in info.artists or [])
        print(f"  {info.title} by {artists} (rating: {item.rating})")


# ━━ Custom fields ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# List custom fields defined for this collection.
fields = user.collection.fields.list()
for field in fields:
    print(f"  [{field.id}] {field.name} ({field.type})")


# ━━ Adding releases and managing instances ━━━━━━━━━━━━━━━━━━━━━━━
# Each copy of a release in your collection is an "instance".
# Deep chaining: folder -> release -> instance.

if WRITES:
    print(
        "Writing: adding a copy of The Downward Spiral to folder 1, rating it, "
        "setting custom field 1 on it, then removing that copy."
    )
    # Add a release to a folder.  Folder 1 = "Uncategorized".
    # The response identifies the copy you just created.  Keep it: the same
    # release can sit in your collection several times, and this instance id
    # is the only way to tell your new copy from the ones already there.
    created = user.collection.folders.get(1).releases.create(release_id=352665)
    instance_id = created.instance_id

    # Everything below edits the copy created above, so cleanup runs in a
    # `finally`: a failed edit must still not leave the example's copy behind.
    try:
        print(f"Added instance #{instance_id} ({created.resource_url})")
        # Get a reference to that instance.  This is a lightweight ref object —
        # no HTTP calls yet.
        instance_ref = (
            user.collection.folders.get(1)  # folder (no HTTP)
            .releases.get(352665)  # release ref (no HTTP)
            .instances.get(instance_id)  # instance ref (no HTTP)
        )

        # Update instance fields (e.g. rating).
        user.collection.folders.get(1).releases.get(352665).instances.update(
            instance_id,
            rating=5,
        )

        # Update a custom field value on that instance.
        # Navigate: folder -> release -> instance -> fields -> update
        instance_ref.fields.update(field_id=1, value="Signed copy")
    finally:
        # Remove only the copy this example created.
        user.collection.folders.get(1).releases.get(352665).instances.delete(
            instance_id
        )
else:
    print(WRITES_OFF.format("adding and editing a collection copy"))


# ━━ Collection value ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

value = user.collection.value.get()
print(f"Minimum: {value.minimum}")
print(f"Median:  {value.median}")
print(f"Maximum: {value.maximum}")


# ━━ Cross-folder release lookup ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Find all instances of a release across all folders.
for item in user.collection.releases.get(352665).list():
    print(f"  Folder {item.folder_id}, instance {item.instance_id}")


# ━━ Wantlist ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# List the wantlist one page at a time, noting every release already wanted.
# Iterating user.wantlist.list() is simpler, but this example must know the
# scan was complete before it writes (see below). fetch() returns one page with
# its metadata, even a page that lists no want, which iteration skips silently.
first = user.wantlist.list(page=1, per_page=100).fetch()
count, size = first.total_items, first.per_page
wanted: set[int] = set()
pages = 0
complete = False
if count is not None and size is not None and size > 0:
    pages = math.ceil(count / size)
    # An empty wantlist may report one page or none.
    complete = first.total_pages in (pages, max(pages, 1))
number, page = 1, first
while True:
    for want in page.items:
        wanted.add(want.id)
        if want.basic_information:
            print(f"  {want.basic_information.title} (rating: {want.rating})")
    # Each page carries its own number and page 1's size, count and page total,
    # lists no more wants than its size, and links onward only if pages follow.
    complete = (
        complete
        and (page.page, page.per_page, page.total_items, page.total_pages)
        == (number, size, count, first.total_pages)
        and len(page.items) <= (size or 0)
        and bool(page.urls.get("next")) == (number < pages)
    )
    if not complete or number >= pages:
        break
    number += 1
    page = user.wantlist.list(page=number, per_page=100).fetch()
# Not seeing a want proves it absent only if every want counted was listed:
# after a write, Discogs can count a want before it lists it.
complete = complete and len(wanted) == count

# Everything below edits and then removes the want, so it runs only when this
# example adds it: an existing want keeps its notes and rating.
if not WRITES:
    print(WRITES_OFF.format("the wantlist writes"))
elif 352665 in wanted:
    print("The Downward Spiral is already wanted; leaving that want as it is.")
elif not complete:
    counted = "no want count" if count is None else f"a want count of {count}"
    paged = (
        "no page count"
        if first.total_pages is None
        else f"a page count of {first.total_pages}"
    )
    listed = f"{len(wanted)} distinct want{'' if len(wanted) == 1 else 's'}"
    print(
        "Skipping the wantlist writes: the listing may hide The Downward Spiral. "
        f"Page 1 reported {counted} and {paged}, and the scan listed {listed} "
        "before it ended or reached a page that disagreed."
    )
else:
    print(
        "Writing: adding The Downward Spiral to the wantlist, setting its notes "
        "and rating, then removing it."
    )
    # Add to wantlist. The endpoint takes the release id and nothing else:
    # Discogs discards notes and ratings sent here.
    want = user.wantlist.create(release_id=352665)
    try:
        print(f"Added want #{want.id}")
        # Notes and rating are set by the update call.
        user.wantlist.update(352665, notes="Looking for original US pressing", rating=4)
    finally:
        # Remove only the want this example added, even if the update failed.
        user.wantlist.delete(352665)

# Release the client's connections.
client.close()
