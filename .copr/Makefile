NAME := $(shell awk '/^Name:/ {print $$2; exit}' $(spec))
VERSION := $(shell awk '/^Version:/ {print $$2; exit}' $(spec))
TARBALL := $(NAME)-$(VERSION).tar.gz

srpm:
	@if [ "$$(id -u)" -eq 0 ]; then dnf -y install rpmdevtools git-core; fi
	git archive --format=tar.gz --prefix=$(NAME)-$(VERSION)/ -o "$(outdir)/$(TARBALL)" HEAD
	rpmbuild -D "_srcrpmdir $(outdir)" -D "_sourcedir $(outdir)" -bs "$(spec)"; rc=$$?; rm -f "$(outdir)/$(TARBALL)"; exit $$rc
