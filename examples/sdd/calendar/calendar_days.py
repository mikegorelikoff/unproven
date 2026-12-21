# @contract deadline/v1
# @requires first_day: day >= -10000
# @requires last_day: day <= 10000
# @ensures seven_days: result == day + 7
def deadline(day):
    return day + 7
