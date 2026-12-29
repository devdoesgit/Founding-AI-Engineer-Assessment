PYTHON ?= python3

.PHONY: run test
run:
	$(PYTHON) -m payables

test:
	$(PYTHON) -m unittest discover -v
