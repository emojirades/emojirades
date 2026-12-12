import logging

from emojirades.bot import configure_parent_logger


def test_configure_parent_logger_replaces_existing_handlers():
    logger = configure_parent_logger(logging.DEBUG, "EmojiradesLoggingTest")

    try:
        assert len(logger.handlers) == 1
        assert logger.level == logging.DEBUG
        first_handler = logger.handlers[0]

        configure_parent_logger(logging.INFO, "EmojiradesLoggingTest")

        assert len(logger.handlers) == 1
        assert logger.handlers[0] is not first_handler
        assert logger.level == logging.INFO
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
        logger.setLevel(logging.NOTSET)
        logger.propagate = True


def test_child_logger_inherits_configured_parent_handler():
    parent = configure_parent_logger(logging.DEBUG, "EmojiradesLoggingTest")
    records = []

    class CaptureHandler(logging.Handler):
        def emit(self, record):
            records.append((record.name, record.getMessage()))

    # Remove the JSON handler so this test doesn't write to stderr.
    for handler in list(parent.handlers):
        parent.removeHandler(handler)
    capture = CaptureHandler()
    parent.addHandler(capture)

    try:
        logging.getLogger("EmojiradesLoggingTest.child").debug("hello")
    finally:
        parent.removeHandler(capture)
        parent.setLevel(logging.NOTSET)
        parent.propagate = True

    assert records == [("EmojiradesLoggingTest.child", "hello")]
