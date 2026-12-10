<img src=https://user-images.githubusercontent.com/135344/219700265-0a9b152f-7285-4607-bbce-0c9aeddd520b.svg width=300>

This is a pytest plug-in which automatically selects and re-executes
only tests affected by recent changes. How is this possible in dynamic
language like Python and how reliable is it? Read here: [Determining
affected tests](https://testmon.org/blog/determining-affected-tests/?ref=readme)

## Quickstart

    pip install pytest-testmon

    # build the dependency database and save it to .testmondata
    pytest --testmon

    # change some of your code (with test coverage)

    # only run tests affected by recent changes
    pytest --testmon

    # or run all the tests, the ones most likely to fail first,
    # and stop at the first failure
    pytest --testmon-noselect -x

To learn more about different options you can use with testmon, please
head to [testmon.org](https://testmon.org/local/?ref=readme)

## CI

Millions of CI jobs use testmon to make testing more efficient. To learn how
to set it up, head to [testmon.org](https://testmon.org/ci/?ref=readme).
