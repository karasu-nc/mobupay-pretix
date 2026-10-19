all: localecompile
LNGS:=$(shell find pretix_mobupay/locale -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sed 's/^/-l /')

localecompile:
	cd pretix_mobupay && django-admin compilemessages

localegen:
	cd pretix_mobupay && django-admin makemessages --add-location file --keep-pot -i "*egg*" $(LNGS)

.PHONY: all localecompile localegen
