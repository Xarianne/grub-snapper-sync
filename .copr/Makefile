srpm:
	@if [ "$$(id -u)" -eq 0 ]; then dnf -y install rpmdevtools; fi
	rpmbuild -D "_srcrpmdir $(outdir)" -D "_sourcedir $(CURDIR)" -bs "$(spec)"
