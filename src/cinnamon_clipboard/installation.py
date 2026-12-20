
"""Installation type configuration.

PACKAGE_MANAGED = True turns off the app's own update check and its Updates page,
for installations that a package repository keeps up to date. The .deb is
published on GitHub Releases, not in an APT repository, so it keeps False:
the GitHub check is how its users hear about new versions.
"""

PACKAGE_MANAGED = False
